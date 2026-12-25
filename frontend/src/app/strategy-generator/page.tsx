"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { LogIn, RefreshCw, Target } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, PanelError, SectionHeader, SkeletonRows, StatCard, StatusPill } from "@/components/common/ui";
import { GeneratorBacktestPanel } from "@/components/tools/generator/GeneratorBacktestPanel";
import { GeneratorCompareModal } from "@/components/tools/generator/GeneratorCompareModal";
import { GeneratorControlBar } from "@/components/tools/generator/GeneratorControlBar";
import { GeneratorDetailDrawer } from "@/components/tools/generator/GeneratorDetailDrawer";
import { GeneratorHistoryTab } from "@/components/tools/generator/GeneratorHistoryTab";
import { GeneratorPareto } from "@/components/tools/generator/GeneratorPareto";
import { GeneratorSavedTab } from "@/components/tools/generator/GeneratorSavedTab";
import { GeneratorTable } from "@/components/tools/generator/GeneratorTable";
import {
  compareCandidates as fetchCompareCandidates,
  explainCandidate,
  fetchCalibration,
  fetchCandidateMargin,
  fetchPreflight,
  fetchRunById,
  fetchRuns,
  fetchSavedCandidates,
  filterAndSortCandidates,
  generateStrategies,
  popBadgeText,
  runBacktest,
  saveCandidate,
  sendCandidateToPaper,
  shadowWatchCandidate,
  trainCalibration,
  unsaveCandidate,
  validateGeneratorForm,
  vetoLabel,
  type BindingSuggestion,
  type CalibrationModel,
  type CandidateQuickFilter,
  type CandidateSortKey,
  type GeneratorBacktest,
  type GeneratorCandidate,
  type GeneratorFormErrors,
  type GeneratorFormState,
  type GeneratorHorizon,
  type GeneratorPreflight,
  type GeneratorRun,
  type GeneratorRunSummary,
} from "@/components/tools/generatorData";
import { ApiError, describeApiError, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstDateTime, formatNumber } from "@/lib/format";

type WorkspaceTab = "generate" | "saved" | "history" | "calibration" | "backtest";

const DEFAULT_FORM: GeneratorFormState = {
  popTargetPct: 50,
  profitTargetPct: "",
  maxLossPct: "",
  capitalInr: "",
  underlying: "NIFTY",
  source: "LIVE",
  presetCode: null,
  expiryDate: "",
  expiryMode: "SINGLE",
  horizon: "AUTO",
  families: [],
  direction: "ALL",
  payoffType: "ALL",
  wingWidthMinSteps: "",
  wingWidthMaxSteps: "",
};

function humanise(code: string | null): string {
  if (!code) return "Unavailable";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

export default function StrategyGeneratorPage() {
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const authed = authenticated === true;

  const [tab, setTab] = useState<WorkspaceTab>("generate");
  const [form, setForm] = useState<GeneratorFormState>(DEFAULT_FORM);
  const [formErrors, setFormErrors] = useState<GeneratorFormErrors>({});

  const [preflight, setPreflight] = useState<GeneratorPreflight | null>(null);
  const [preflightLoading, setPreflightLoading] = useState(false);

  const [run, setRun] = useState<GeneratorRun | null>(null);
  const [generating, setGenerating] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [staleChain, setStaleChain] = useState<{ message: string; snapshotTs: string | null } | null>(null);

  const [tableFilter, setTableFilter] = useState<CandidateQuickFilter>("ALL");
  const [sortKey, setSortKey] = useState<CandidateSortKey>("rank");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("asc");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [compareIds, setCompareIds] = useState<string[]>([]);
  const [compareOpen, setCompareOpen] = useState(false);
  const [compareItems, setCompareItems] = useState<GeneratorCandidate[]>([]);

  const [savedList, setSavedList] = useState<GeneratorCandidate[]>([]);
  const [savedLoading, setSavedLoading] = useState(false);
  const [savedError, setSavedError] = useState<string | null>(null);
  const [savedIds, setSavedIds] = useState<Record<string, boolean>>({});

  const [runsList, setRunsList] = useState<GeneratorRunSummary[]>([]);
  const [runsLoading, setRunsLoading] = useState(false);
  const [runsError, setRunsError] = useState<string | null>(null);

  const [calibration, setCalibration] = useState<CalibrationModel | null>(null);
  const [calibrationError, setCalibrationError] = useState<string | null>(null);
  const [calibrationLoading, setCalibrationLoading] = useState(false);
  const [training, setTraining] = useState(false);
  const [calibrationNotice, setCalibrationNotice] = useState<string | null>(null);

  const [btStart, setBtStart] = useState("");
  const [btEnd, setBtEnd] = useState("");
  const [btIncludePaper, setBtIncludePaper] = useState(false);
  const [btError, setBtError] = useState<string | null>(null);
  const [backtest, setBacktest] = useState<GeneratorBacktest | null>(null);
  const [backtestBusy, setBacktestBusy] = useState(false);

  const [confirmPaper, setConfirmPaper] = useState<GeneratorCandidate | null>(null);
  const [confirmShadow, setConfirmShadow] = useState<GeneratorCandidate | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [proposalByCandidate, setProposalByCandidate] = useState<Record<string, string | null>>({});
  const [shadowIds, setShadowIds] = useState<Record<string, boolean>>({});
  const [actionNotice, setActionNotice] = useState<{
    tone: "success" | "error" | "info";
    message: string;
    proposalId?: string | null;
  } | null>(null);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  const loadPreflight = useCallback(async (underlying: string) => {
    setPreflightLoading(true);
    try {
      const data = await fetchPreflight(underlying);
      setPreflight(data);
    } catch {
      setPreflight(null);
    } finally {
      setPreflightLoading(false);
    }
  }, []);

  const loadCalibration = useCallback(async () => {
    setCalibrationLoading(true);
    try {
      const data = await fetchCalibration();
      setCalibration(data);
      setCalibrationError(null);
    } catch (e) {
      setCalibrationError(describeApiError(e, "Calibration status could not be loaded.").message);
    } finally {
      setCalibrationLoading(false);
    }
  }, []);

  const loadSaved = useCallback(async () => {
    setSavedLoading(true);
    try {
      const data = await fetchSavedCandidates();
      setSavedList(data);
      const map: Record<string, boolean> = {};
      for (const c of data) map[c.candidateId] = true;
      setSavedIds((prev) => ({ ...prev, ...map }));
      setSavedError(null);
    } catch (e) {
      setSavedError(describeApiError(e, "Saved candidates could not be loaded.").message);
    } finally {
      setSavedLoading(false);
    }
  }, []);

  const loadRuns = useCallback(async () => {
    setRunsLoading(true);
    try {
      const data = await fetchRuns({ limit: 30 });
      setRunsList(data);
      setRunsError(null);
    } catch (e) {
      setRunsError(describeApiError(e, "Run history could not be loaded.").message);
    } finally {
      setRunsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!authed) return;
    void loadPreflight(form.underlying);
  }, [authed, form.underlying, loadPreflight]);

  useEffect(() => {
    if (!authed) return;
    void loadCalibration();
    void loadSaved();
    void loadRuns();
    if (typeof window !== "undefined") {
      const rid = new URLSearchParams(window.location.search).get("run_id");
      if (rid) {
        void fetchRunById(rid)
          .then((loaded) => setRun(loaded))
          .catch(() => undefined);
      }
    }
  }, [authed, loadCalibration, loadSaved, loadRuns]);

  const executeGenerate = useCallback(
    async (overrideForm?: GeneratorFormState) => {
      const activeForm = overrideForm ?? form;
      const errors = validateGeneratorForm(activeForm);
      setFormErrors(errors);
      if (Object.keys(errors).length > 0) return;
      setGenerating(true);
      setRunError(null);
      setStaleChain(null);
      setActionNotice(null);
      setTab("generate");
      try {
        const data = await generateStrategies(activeForm);
        setRun(data);
        setCalibration(data.calibration);
        setSelectedId(null);
        setTableFilter("ALL");
        if (typeof window !== "undefined" && data.runId) {
          const url = new URL(window.location.href);
          url.searchParams.set("run_id", data.runId);
          window.history.replaceState({}, "", url.toString());
        }
        void loadRuns();
        void loadPreflight(activeForm.underlying);
      } catch (e) {
        if (e instanceof ApiError && e.code === "STALE_CHAIN") {
          const isoMatch = `${e.message} ${e.details}`.match(
            /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?/
          );
          setStaleChain({ message: e.message, snapshotTs: isoMatch ? isoMatch[0] : null });
        } else {
          setRunError(describeApiError(e, "Generation failed. Please try again.").message);
        }
      } finally {
        setGenerating(false);
      }
    },
    [form, loadPreflight, loadRuns]
  );

  const handleApplySuggestion = (suggestion: BindingSuggestion) => {
    const patch = suggestion.patch;
    const next: GeneratorFormState = {
      ...form,
      presetCode: null,
      ...(patch.pop_target_pct !== undefined ? { popTargetPct: patch.pop_target_pct } : {}),
      ...(patch.capital_inr !== undefined ? { capitalInr: String(patch.capital_inr) } : {}),
      ...(patch.max_loss_pct !== undefined ? { maxLossPct: String(patch.max_loss_pct) } : {}),
      ...(patch.profit_target_pct !== undefined ? { profitTargetPct: String(patch.profit_target_pct) } : {}),
      ...(patch.horizon !== undefined ? { horizon: patch.horizon } : {}),
      ...(patch.expiry_mode !== undefined ? { expiryMode: patch.expiry_mode, expiryDate: "" } : {}),
    };
    setForm(next);
    void executeGenerate(next);
  };

  async function handleLoadRun(runId: string) {
    setGenerating(true);
    setRunError(null);
    setTab("generate");
    try {
      const loaded = await fetchRunById(runId);
      setRun(loaded);
      setCalibration(loaded.calibration);
      setSelectedId(null);
      if (typeof window !== "undefined") {
        const url = new URL(window.location.href);
        url.searchParams.set("run_id", loaded.runId);
        window.history.replaceState({}, "", url.toString());
      }
    } catch (e) {
      setRunError(describeApiError(e, "Could not load the selected run.").message);
    } finally {
      setGenerating(false);
    }
  }

  function handleRerun(summary: GeneratorRunSummary) {
    const next: GeneratorFormState = {
      ...form,
      underlying: summary.underlying,
      popTargetPct: summary.popTargetPct ?? form.popTargetPct,
      capitalInr: summary.capitalInr !== null ? String(Math.round(summary.capitalInr)) : "",
      maxLossPct: summary.maxLossPct !== null ? String(summary.maxLossPct) : "",
      profitTargetPct: summary.profitTargetPct !== null ? String(summary.profitTargetPct) : "",
      horizon: (summary.horizon as GeneratorHorizon) || "AUTO",
      expiryMode: summary.expiryMode === "MULTI" ? "MULTI" : "SINGLE",
      expiryDate: summary.expiryMode === "MULTI" ? "" : (summary.expiryDate ?? ""),
      source: summary.runType === "RECORDED" ? "RECORDED" : "LIVE",
      presetCode: summary.preset,
    };
    setForm(next);
    void executeGenerate(next);
  }

  async function handleToggleSave(c: GeneratorCandidate, nextSaved: boolean) {
    setBusyKey(`${c.candidateId}:save`);
    try {
      if (nextSaved) {
        await saveCandidate(c.candidateId);
        setSavedIds((prev) => ({ ...prev, [c.candidateId]: true }));
        setActionNotice({ tone: "success", message: `Saved “${c.label}”.` });
      } else {
        await unsaveCandidate(c.candidateId);
        setSavedIds((prev) => ({ ...prev, [c.candidateId]: false }));
        setSavedList((prev) => prev.filter((item) => item.candidateId !== c.candidateId));
        setActionNotice({ tone: "info", message: `Removed “${c.label}” from saved candidates.` });
      }
      setRun((prev) =>
        prev
          ? {
              ...prev,
              candidates: prev.candidates.map((item) =>
                item.candidateId === c.candidateId ? { ...item, saved: nextSaved } : item
              ),
            }
          : prev
      );
      if (nextSaved) void loadSaved();
    } catch (e) {
      setActionNotice({ tone: "error", message: describeApiError(e, "Save update failed.").message });
    } finally {
      setBusyKey(null);
    }
  }

  async function handleExplain(c: GeneratorCandidate) {
    setBusyKey(`${c.candidateId}:explain`);
    try {
      const explanation = await explainCandidate(c.candidateId);
      setRun((prev) =>
        prev
          ? {
              ...prev,
              candidates: prev.candidates.map((cand) =>
                cand.candidateId === c.candidateId ? { ...cand, explanation } : cand
              ),
            }
          : prev
      );
      setSavedList((prev) =>
        prev.map((cand) => (cand.candidateId === c.candidateId ? { ...cand, explanation } : cand))
      );
      setActionNotice({ tone: "info", message: `Explanation updated for “${c.label}”.` });
    } catch (e) {
      setActionNotice({ tone: "error", message: describeApiError(e, "Explanation failed.").message });
    } finally {
      setBusyKey(null);
    }
  }

  async function handleRefreshMargin(c: GeneratorCandidate) {
    setBusyKey(`${c.candidateId}:margin`);
    try {
      const updated = await fetchCandidateMargin(c.candidateId);
      setRun((prev) =>
        prev
          ? {
              ...prev,
              candidates: prev.candidates.map((cand) =>
                cand.candidateId === c.candidateId ? updated : cand
              ),
            }
          : prev
      );
      setActionNotice({ tone: "info", message: `Margin refreshed for “${c.label}”.` });
    } catch (e) {
      setActionNotice({ tone: "error", message: describeApiError(e, "Margin refresh failed.").message });
    } finally {
      setBusyKey(null);
    }
  }

  async function executeSendToPaper(c: GeneratorCandidate) {
    setBusyKey(`${c.candidateId}:paper`);
    try {
      const res = await sendCandidateToPaper(c.candidateId);
      setProposalByCandidate((prev) => ({ ...prev, [c.candidateId]: res.proposalId }));
      setConfirmPaper(null);
      setActionNotice({
        tone: "success",
        message: `Proposal created for “${c.label}”${res.proposalId ? ` (${res.proposalId})` : ""}. Review and approve in Approvals; no order was placed.`,
        proposalId: res.proposalId,
      });
    } catch (e) {
      setConfirmPaper(null);
      setActionNotice({ tone: "error", message: describeApiError(e, "Send to Paper failed.").message });
    } finally {
      setBusyKey(null);
    }
  }

  async function executeShadowWatch(c: GeneratorCandidate) {
    setBusyKey(`${c.candidateId}:shadow`);
    try {
      const res = await shadowWatchCandidate(c.candidateId);
      setShadowIds((prev) => ({ ...prev, [c.candidateId]: true }));
      setConfirmShadow(null);
      setActionNotice({
        tone: res.duplicate ? "info" : "success",
        message: res.duplicate
          ? `“${c.label}” is already queued for shadow watch.`
          : `“${c.label}” queued for counterfactual shadow watch. No order placed.`,
      });
    } catch (e) {
      setConfirmShadow(null);
      setActionNotice({ tone: "error", message: describeApiError(e, "Shadow watch failed.").message });
    } finally {
      setBusyKey(null);
    }
  }

  async function handleTrainCalibration() {
    setTraining(true);
    setCalibrationNotice(null);
    try {
      const data = await trainCalibration();
      setCalibration(data);
      setCalibrationNotice(
        data.trained === false || data.status.toUpperCase().includes("UNCALIBRATED")
          ? `Calibration not trained yet: ${data.message ?? "fewer than 30 settled candidates in any POP bucket."}`
          : `Calibration trained: ${popBadgeText(data)}`
      );
    } catch (e) {
      setCalibrationNotice(describeApiError(e, "Calibration training failed.").message);
    } finally {
      setTraining(false);
    }
  }

  async function handleBacktest() {
    setBtError(null);
    if (!btStart || !btEnd) {
      setBtError("Choose both a start date and an end date for the backtest.");
      return;
    }
    if (btStart > btEnd) {
      setBtError("The start date must be on or before the end date.");
      return;
    }
    setBacktestBusy(true);
    try {
      const data = await runBacktest({
        underlying: form.underlying,
        startDate: btStart,
        endDate: btEnd,
        popTargetPct: form.popTargetPct,
        profitTargetPct: form.profitTargetPct.trim() === "" ? undefined : Number(form.profitTargetPct),
        maxLossPct: form.maxLossPct.trim() === "" ? undefined : Number(form.maxLossPct),
        capitalInr: form.capitalInr.trim() === "" ? undefined : Number(form.capitalInr.replaceAll(",", "")),
        horizon: form.horizon ?? "AUTO",
        direction: form.direction ?? "ALL",
        payoffType: form.payoffType ?? "ALL",
        families: form.families && form.families.length > 0 ? form.families : undefined,
        includePaper: btIncludePaper,
      });
      setBacktest(data);
    } catch (e) {
      setBtError(describeApiError(e, "The backtest failed. Please try again.").message);
    } finally {
      setBacktestBusy(false);
    }
  }

  const handleToggleCompare = (id: string) => {
    setCompareIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : prev.length < 3 ? [...prev, id] : prev
    );
  };

  const handleOpenCompare = async () => {
    const localMap = new Map<string, GeneratorCandidate>();
    for (const c of run?.candidates ?? []) localMap.set(c.candidateId, c);
    for (const c of savedList) localMap.set(c.candidateId, c);
    const localFound = compareIds.map((id) => localMap.get(id)).filter((c): c is GeneratorCandidate => Boolean(c));
    if (localFound.length === compareIds.length) {
      setCompareItems(localFound);
      setCompareOpen(true);
      return;
    }
    try {
      const fetched = await fetchCompareCandidates(compareIds);
      setCompareItems(fetched);
      setCompareOpen(true);
    } catch (e) {
      setActionNotice({ tone: "error", message: describeApiError(e, "Comparison failed.").message });
    }
  };

  const handleSort = (key: CandidateSortKey) => {
    if (sortKey === key) {
      setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir(key === "rank" || key === "maxLoss" || key === "dte" ? "asc" : "desc");
    }
  };

  const displayCandidates = useMemo(
    () => (run ? filterAndSortCandidates(run.candidates, tableFilter, sortKey, sortDir) : []),
    [run, tableFilter, sortKey, sortDir]
  );

  const selectedCandidate = useMemo(() => {
    if (!selectedId) return null;
    return (
      run?.candidates.find((c) => c.candidateId === selectedId) ??
      savedList.find((c) => c.candidateId === selectedId) ??
      compareItems.find((c) => c.candidateId === selectedId) ??
      null
    );
  }, [selectedId, run, savedList, compareItems]);

  const nearestCandidate = useMemo(() => {
    if (!run?.feasibility.nearestCandidateId) return null;
    return run.candidates.find((c) => c.candidateId === run.feasibility.nearestCandidateId) ?? null;
  }, [run]);

  const minCapHint = useMemo(() => {
    if (!run || run.candidates.length === 0) return null;
    const vals = run.candidates
      .map((c) => c.sizing.minCapitalFor1LotInr)
      .filter((v): v is number => v !== null && v > 0);
    return vals.length > 0 ? Math.min(...vals) : null;
  }, [run]);

  const feasible =
    run === null
      ? null
      : run.feasibility.feasible !== null
        ? run.feasibility.feasible
        : (run.actionableCount ?? 0) > 0;

  const calProgress = preflight?.calibrationProgress;
  const calPct = calProgress
    ? Math.min(100, Math.round((calProgress.maxBucketN / Math.max(1, calProgress.targetPerBucket)) * 100))
    : 0;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="POP Strategy Generator"
          subtitle="Institutional defined-risk structure solver — DTE-matched horizon, EV/cost-gated after real charges, multi-expiry comparison, and live calibration tracking."
          badge={<StatusPill tone="paper">PAPER / PROPOSAL ONLY — no auto orders</StatusPill>}
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to use the POP Strategy Generator. No generator data is shown while signed out.
            </p>
            <Link
              href="/login?next=/strategy-generator"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel px-4 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in
            </Link>
          </div>
        )}

        {authed && (
          <>
            <div role="tablist" aria-label="Strategy Generator views" className="flex flex-wrap gap-1 border-b border-terminal-border">
              {(
                [
                  ["generate", "Generate"],
                  ["saved", `Saved (${savedList.length})`],
                  ["history", `History (${runsList.length})`],
                  ["calibration", "Calibration"],
                  ["backtest", "Backtest"],
                ] as Array<[WorkspaceTab, string]>
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  role="tab"
                  aria-selected={tab === id}
                  onClick={() => setTab(id)}
                  className={`border-b-2 px-3.5 py-2 text-xs font-semibold transition-colors ${
                    tab === id
                      ? "border-info text-info"
                      : "border-transparent text-terminal-muted hover:text-terminal-text"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            {actionNotice && (
              <div
                role={actionNotice.tone === "error" ? "alert" : "status"}
                className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                  actionNotice.tone === "success"
                    ? "border-profit-border bg-profit-bg text-profit"
                    : actionNotice.tone === "error"
                      ? "border-loss-border bg-loss-bg text-loss"
                      : "border-info-border bg-info-bg text-info"
                }`}
              >
                <span className="font-medium">{actionNotice.message}</span>
                {actionNotice.proposalId && (
                  <Link
                    href="/approvals"
                    className="inline-flex min-h-[36px] items-center rounded-md bg-info-solid px-3 py-1.5 text-xs font-semibold text-white hover:bg-info-solid-hover"
                  >
                    Open Approvals
                  </Link>
                )}
              </div>
            )}

            {tab === "generate" && (
              <div className="space-y-4">
                <GeneratorControlBar
                  form={form}
                  onChange={setForm}
                  errors={formErrors}
                  onClearErrors={() => setFormErrors({})}
                  preflight={preflight}
                  preflightLoading={preflightLoading}
                  onRefreshPreflight={() => void loadPreflight(form.underlying)}
                  generating={generating}
                  onGenerate={() => void executeGenerate()}
                  minCapHint={minCapHint}
                />

                {staleChain && (
                  <div role="alert" className="rounded-lg border border-loss-border bg-loss-bg px-3.5 py-2.5 text-xs text-loss space-y-2">
                    <p className="font-semibold">Live chain is stale — generation refused</p>
                    <p>
                      {staleChain.snapshotTs ? `Last chain snapshot: ${formatIstDateTime(staleChain.snapshotTs)}. ` : ""}
                      Switch to “Recorded” to evaluate the latest recorded chain, or retry once live quotes update.
                    </p>
                    <div className="flex flex-wrap gap-2">
                      <Button variant="outline" busy={generating} onClick={() => void executeGenerate()}>
                        Retry live
                      </Button>
                      <Button
                        variant="outline"
                        onClick={() => {
                          const next: GeneratorFormState = { ...form, source: "RECORDED" };
                          setForm(next);
                          setStaleChain(null);
                          void executeGenerate(next);
                        }}
                      >
                        Run on latest recorded snapshot
                      </Button>
                    </div>
                  </div>
                )}

                {runError && <PanelError message={runError} onRetry={() => void executeGenerate()} />}

                {generating && <SkeletonRows rows={5} />}

                {!generating && !run && !staleChain && !runError && (
                  <EmptyState
                    icon={Target}
                    title="No generation run yet"
                    description="Pick an underlying, expiry mode (single or compare all active), holding horizon, and POP target — then click Generate."
                  />
                )}

                {!generating && run && (
                  <>
                    <div className="space-y-2">
                      {feasible ? (
                        <NoticeBanner
                          tone="success"
                          message={`Feasible — ${run.actionableCount ?? 0} actionable of ${run.evaluatedCount ?? 0} evaluated (${run.expiriesScanned.length || 1} ${run.expiriesScanned.length > 1 ? "expiries" : "expiry"}${run.durationMs !== null ? `, ${formatNumber(run.durationMs / 1000, 1)}s` : ""}).`}
                        />
                      ) : (
                        <div className="space-y-2 rounded-lg border border-warn-border bg-warn-bg px-3.5 py-2.5 text-xs text-warn">
                          <p>
                            <strong>Not feasible</strong>
                            {run.feasibility.bindingConstraint
                              ? ` — binding constraint: ${vetoLabel(run.feasibility.bindingConstraint)}. `
                              : ". "}
                            {run.feasibility.explanation}
                          </p>
                          {run.feasibility.bindingSuggestions.length > 0 && (
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-semibold">Quick fixes:</span>
                              {run.feasibility.bindingSuggestions.map((sug) => (
                                <button
                                  key={sug.code}
                                  type="button"
                                  onClick={() => handleApplySuggestion(sug)}
                                  className="rounded border border-warn-border bg-terminal-panel px-2.5 py-1 text-data font-semibold text-terminal-text hover:bg-terminal-surface"
                                >
                                  {sug.label}
                                </button>
                              ))}
                              {nearestCandidate && (
                                <button
                                  type="button"
                                  onClick={() => setSelectedId(nearestCandidate.candidateId)}
                                  className="rounded border border-info-border bg-info-bg px-2.5 py-1 text-data font-semibold text-info"
                                >
                                  Inspect nearest
                                </button>
                              )}
                            </div>
                          )}
                        </div>
                      )}
                    </div>

                    <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
                      <StatCard
                        label={`${run.underlying} spot`}
                        value={run.chain.spotPrice !== null ? formatNumber(run.chain.spotPrice, 2) : "—"}
                        sub={
                          run.chain.atmIvPct !== null
                            ? `ATM IV ${formatNumber(run.chain.atmIvPct, 1)}%`
                            : "ATM IV unavailable"
                        }
                      />
                      <StatCard
                        label="Evaluated / Actionable"
                        value={`${run.evaluatedCount ?? 0} / ${run.actionableCount ?? 0}`}
                        sub={
                          run.expiriesScanned.length > 1
                            ? `${run.expiriesScanned.length} expiries · ${humanise(run.horizon)}`
                            : `${run.expiryDate ?? "—"} · ${humanise(run.horizon)}`
                        }
                      />
                      <StatCard
                        label="Regime & RV"
                        value={humanise(run.regime.labRegime)}
                        sub={
                          run.regime.realizedVolPct !== null
                            ? `HV20 ${formatNumber(run.regime.realizedVolPct, 1)}%`
                            : "RV unavailable"
                        }
                      />
                      <StatCard
                        label={`Heat (${run.portfolio.executionMode ?? "PAPER"})`}
                        value={
                          run.portfolio.heatBeforePct !== null
                            ? `${formatNumber(run.portfolio.heatBeforePct, 2)}%`
                            : "0.00%"
                        }
                        sub={`${run.portfolio.openPositions ?? 0} open · Live ${run.portfolio.live?.openPositions ?? 0}`}
                      />
                      <StatCard
                        label="Calibration"
                        value={run.calibration.status === "CALIBRATED" ? "Calibrated" : "Uncalibrated"}
                        sub={
                          run.durationMs !== null
                            ? `n=${run.calibration.nSettled} · run ${formatNumber(run.durationMs / 1000, 1)}s`
                            : `n=${run.calibration.nSettled} settled`
                        }
                      />
                    </div>

                    {run.pareto.length > 0 && (
                      <div className="terminal-card p-3.5 space-y-2">
                        <SectionHeader title="POP vs EV — Interactive Pareto Frontier" />
                        <GeneratorPareto
                          points={run.pareto}
                          candidates={run.candidates}
                          popTargetPct={form.popTargetPct}
                          selectedCandidateId={selectedId}
                          onSelectCandidate={(id) => setSelectedId(id)}
                        />
                      </div>
                    )}

                    <GeneratorTable
                      candidates={displayCandidates}
                      totalEvaluated={run.evaluatedCount}
                      filter={tableFilter}
                      onFilterChange={setTableFilter}
                      sortKey={sortKey}
                      sortDir={sortDir}
                      onSort={handleSort}
                      selectedCandidateId={selectedId}
                      nearestCandidateId={run.feasibility.nearestCandidateId}
                      compareIds={compareIds}
                      onToggleCompare={handleToggleCompare}
                      onOpenCompare={() => void handleOpenCompare()}
                      onInspect={(c) => setSelectedId(c.candidateId)}
                      savedIds={savedIds}
                      onToggleSave={(c, next) => void handleToggleSave(c, next)}
                      busyKey={busyKey}
                    />
                  </>
                )}
              </div>
            )}

            {tab === "saved" && (
              <GeneratorSavedTab
                saved={savedList}
                loading={savedLoading}
                error={savedError}
                onRefresh={() => void loadSaved()}
                onInspect={(c) => setSelectedId(c.candidateId)}
                onUnsave={(c) => void handleToggleSave(c, false)}
                onToggleCompare={handleToggleCompare}
                compareIds={compareIds}
                onOpenCompare={() => void handleOpenCompare()}
                busyKey={busyKey}
              />
            )}

            {tab === "history" && (
              <GeneratorHistoryTab
                runs={runsList}
                loading={runsLoading}
                error={runsError}
                onRefresh={() => void loadRuns()}
                onLoadRun={(id) => void handleLoadRun(id)}
                onRerun={handleRerun}
              />
            )}

            {tab === "calibration" && (
              <section aria-label="POP calibration" className="terminal-card p-4 space-y-3">
                <SectionHeader
                  title="POP calibration & evidence progress"
                  actions={
                    <div className="flex gap-1.5">
                      <Button variant="outline" busy={calibrationLoading} onClick={() => void loadCalibration()}>
                        <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                        Refresh
                      </Button>
                      <Button variant="primary" busy={training} busyLabel="Training…" onClick={() => void handleTrainCalibration()}>
                        Train calibration
                      </Button>
                    </div>
                  }
                />
                {calProgress && (
                  <div className="space-y-1.5 rounded border border-terminal-border bg-terminal-bg p-3 text-xs">
                    <div className="flex flex-wrap justify-between gap-2 tabular-nums">
                      <span>
                        Progress to first trainable bucket:{" "}
                        <strong>{calProgress.maxBucketN} / {calProgress.targetPerBucket}</strong> settled
                      </span>
                      <span className="text-terminal-muted">
                        {formatNumber(calProgress.nOpen, 0)} open · {formatNumber(calProgress.nSettled, 0)} settled total
                      </span>
                    </div>
                    <div className="h-2 w-full overflow-hidden rounded bg-terminal-surface">
                      <div className="h-full bg-info-solid transition-all" style={{ width: `${calPct}%` }} />
                    </div>
                  </div>
                )}
                {calibrationLoading && !calibration ? (
                  <SkeletonRows rows={3} />
                ) : calibrationError && !calibration ? (
                  <PanelError message={calibrationError} onRetry={() => void loadCalibration()} />
                ) : calibration ? (
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <StatusPill tone={calibration.status === "CALIBRATED" ? "profit" : "warn"}>
                        {popBadgeText(calibration)}
                      </StatusPill>
                      {calibration.method && (
                        <span className="text-data text-terminal-muted">
                          Method: {humanise(calibration.method)}
                          {calibration.trainedAt ? ` · trained ${formatIstDateTime(calibration.trainedAt)}` : ""}
                        </span>
                      )}
                    </div>
                    {calibration.buckets.some((b) => (b.n ?? 0) > 0) ? (
                      <Table caption="POP calibration buckets" className="min-w-[520px]">
                        <TableHead>
                          <Tr>
                            <Th scope="col">POP bucket</Th>
                            <Th scope="col">Settled (n)</Th>
                            <Th scope="col">Realised win rate</Th>
                            <Th scope="col">Mean predicted POP</Th>
                            <Th scope="col">Brier</Th>
                          </Tr>
                        </TableHead>
                        <tbody className="divide-y divide-terminal-border">
                          {calibration.buckets.map((b) => (
                            <Tr key={b.bucket}>
                              <Th scope="row">{b.bucket}%</Th>
                              <Td className="font-mono tabular-nums">{b.n !== null ? formatNumber(b.n, 0) : "—"}</Td>
                              <Td className="font-mono tabular-nums">{b.realizedRatePct !== null ? `${formatNumber(b.realizedRatePct, 1)}%` : "—"}</Td>
                              <Td className="font-mono tabular-nums">{b.meanPredictedPct !== null ? `${formatNumber(b.meanPredictedPct, 1)}%` : "—"}</Td>
                              <Td className="font-mono tabular-nums">{b.brier !== null ? formatNumber(b.brier, 3) : "—"}</Td>
                            </Tr>
                          ))}
                        </tbody>
                      </Table>
                    ) : (
                      <p className="text-xs text-terminal-muted">
                        No settled POP_GENERATOR candidates yet. New generator runs record leg expiry dates and receive a dedicated settlement slice so calibration fills automatically as expiries settle.
                      </p>
                    )}
                    {calibrationNotice && (
                      <NoticeBanner
                        tone={calibrationNotice.toLowerCase().includes("fail") ? "error" : "info"}
                        message={calibrationNotice}
                      />
                    )}
                  </div>
                ) : null}
              </section>
            )}

            {tab === "backtest" && (
              <GeneratorBacktestPanel
                form={form}
                btStart={btStart}
                btEnd={btEnd}
                includePaper={btIncludePaper}
                onStartChange={setBtStart}
                onEndChange={setBtEnd}
                onIncludePaperChange={setBtIncludePaper}
                btError={btError}
                backtest={backtest}
                busy={backtestBusy}
                onRun={() => void handleBacktest()}
              />
            )}
          </>
        )}

        {selectedCandidate && (
          <GeneratorDetailDrawer
            candidate={selectedCandidate}
            run={run}
            onClose={() => setSelectedId(null)}
            onSendToPaper={(c) => setConfirmPaper(c)}
            onShadowWatch={(c) => setConfirmShadow(c)}
            onToggleSave={(c, next) => void handleToggleSave(c, next)}
            onExplain={(c) => void handleExplain(c)}
            onRefreshMargin={(c) => void handleRefreshMargin(c)}
            onToggleCompare={handleToggleCompare}
            isCompared={compareIds.includes(selectedCandidate.candidateId)}
            saved={savedIds[selectedCandidate.candidateId] ?? selectedCandidate.saved}
            shadowWatched={
              shadowIds[selectedCandidate.candidateId] ??
              selectedCandidate.actionStatus === "SHADOW_WATCH"
            }
            proposalId={
              proposalByCandidate[selectedCandidate.candidateId] ??
              selectedCandidate.proposalId
            }
            busyKey={busyKey}
          />
        )}

        {compareOpen && (
          <GeneratorCompareModal
            candidates={compareItems}
            onClose={() => setCompareOpen(false)}
            onInspect={(c) => {
              setCompareOpen(false);
              setSelectedId(c.candidateId);
            }}
            onRemove={(id) => {
              setCompareIds((prev) => prev.filter((x) => x !== id));
              setCompareItems((prev) => prev.filter((c) => c.candidateId !== id));
            }}
          />
        )}

        <ConfirmAction
          open={confirmPaper !== null}
          title="Send this candidate to Paper?"
          body={
            confirmPaper ? (
              <div className="space-y-2">
                <p>
                  “{confirmPaper.label}” — max loss{" "}
                  <strong>
                    {confirmPaper.sizing.maxLossTotalInr !== null
                      ? formatInr(confirmPaper.sizing.maxLossTotalInr, 0)
                      : "Unavailable"}
                  </strong>{" "}
                  {confirmPaper.sizing.lots !== null ? `across ${confirmPaper.sizing.lots} lot(s)` : ""}.
                </p>
                <p>
                  Creates a standard TradeProposal for review in Approvals; no order is placed automatically.
                </p>
              </div>
            ) : null
          }
          confirmLabel="Create paper proposal"
          busy={confirmPaper !== null && busyKey === `${confirmPaper.candidateId}:paper`}
          onConfirm={() => {
            if (confirmPaper) void executeSendToPaper(confirmPaper);
          }}
          onCancel={() => setConfirmPaper(null)}
        />

        <ConfirmAction
          open={confirmShadow !== null}
          title="Shadow-watch this candidate?"
          body={
            confirmShadow ? (
              <div className="space-y-2">
                <p>
                  “{confirmShadow.label}” will be tracked counterfactually in shadow mode for POP calibration evidence.
                </p>
                <p>No order is placed and no capital is reserved.</p>
              </div>
            ) : null
          }
          confirmLabel="Start shadow watch"
          busy={confirmShadow !== null && busyKey === `${confirmShadow.candidateId}:shadow`}
          onConfirm={() => {
            if (confirmShadow) void executeShadowWatch(confirmShadow);
          }}
          onCancel={() => setConfirmShadow(null)}
        />
      </div>
    </AppShell>
  );
}
