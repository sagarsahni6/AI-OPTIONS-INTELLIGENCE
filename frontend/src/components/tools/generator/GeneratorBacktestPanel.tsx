"use client";

import React from "react";
import { NoticeBanner } from "@/components/common/TerminalUI";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, SectionHeader, SkeletonRows, StatusPill } from "@/components/common/ui";
import type { GeneratorBacktest, GeneratorFormState } from "@/components/tools/generatorData";
import { formatInr, formatNumber } from "@/lib/format";

function humanise(code: string | null): string {
  if (!code) return "Unavailable";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

export function GeneratorBacktestPanel({
  form,
  btStart,
  btEnd,
  includePaper,
  onStartChange,
  onEndChange,
  onIncludePaperChange,
  btError,
  backtest,
  busy,
  onRun,
}: {
  form: GeneratorFormState;
  btStart: string;
  btEnd: string;
  includePaper: boolean;
  onStartChange: (v: string) => void;
  onEndChange: (v: string) => void;
  onIncludePaperChange: (v: boolean) => void;
  btError: string | null;
  backtest: GeneratorBacktest | null;
  busy: boolean;
  onRun: () => void;
}) {
  const provEntries = backtest ? Object.entries(backtest.provenanceMix) : [];

  return (
    <section aria-label="Generator backtest" className="terminal-card p-4 space-y-3">
      <SectionHeader title="Backtest (recorded history)" />
      <p className="text-data text-terminal-muted">
        Replays the generator on recorded chains using your active constraints (underlying{" "}
        <strong>{form.underlying}</strong>, horizon{" "}
        <strong>{humanise(form.horizon ?? "AUTO")}</strong>, POP target{" "}
        <strong>{formatNumber(form.popTargetPct, 0)}%</strong>). Defaults strictly to{" "}
        <strong>LIVE</strong>-provenance snapshots.
      </p>

      <div className="flex flex-wrap items-end gap-3">
        <div className="space-y-1">
          <label htmlFor="bt-start" className="block text-data font-medium text-terminal-text">
            Start date
          </label>
          <input
            id="bt-start"
            type="date"
            value={btStart}
            onChange={(e) => onStartChange(e.target.value)}
            className="terminal-input min-h-[40px]"
          />
        </div>
        <div className="space-y-1">
          <label htmlFor="bt-end" className="block text-data font-medium text-terminal-text">
            End date
          </label>
          <input
            id="bt-end"
            type="date"
            value={btEnd}
            onChange={(e) => onEndChange(e.target.value)}
            className="terminal-input min-h-[40px]"
          />
        </div>
        <label className="flex min-h-[40px] cursor-pointer items-center gap-2 rounded border border-terminal-border bg-terminal-bg px-3 text-data text-terminal-secondary">
          <input
            type="checkbox"
            checked={includePaper}
            onChange={(e) => onIncludePaperChange(e.target.checked)}
            className="h-4 w-4"
          />
          Include PAPER snapshots (non-live warning)
        </label>
        <Button variant="primary" busy={busy} busyLabel="Running backtest…" onClick={onRun}>
          Run backtest
        </Button>
      </div>

      {btError && (
        <p role="alert" className="text-data font-semibold text-loss">{btError}</p>
      )}

      {busy && <SkeletonRows rows={3} />}

      {backtest && !busy && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill tone={backtest.status.toUpperCase() === "OK" ? "profit" : "warn"}>
              Status: {humanise(backtest.status)}
            </StatusPill>
            <StatusPill tone={backtest.includePaper ? "warn" : "info"}>
              {backtest.includePaper ? "Mixed (LIVE + PAPER)" : "LIVE-only"}
            </StatusPill>
            <span className="text-data text-terminal-muted tabular-nums">
              {backtest.underlying ?? form.underlying}
              {backtest.startDate && backtest.endDate ? ` · ${backtest.startDate} → ${backtest.endDate}` : ""}
              {backtest.evaluatedCount !== null ? ` · ${formatNumber(backtest.evaluatedCount, 0)} evaluated` : ""}
              {backtest.settledCount !== null ? ` · ${formatNumber(backtest.settledCount, 0)} settled` : ""}
              {backtest.skippedCount !== null ? ` · ${formatNumber(backtest.skippedCount, 0)} skipped` : ""}
            </span>
          </div>

          {backtest.provenanceWarning && (
            <NoticeBanner tone="warning" message={backtest.provenanceWarning} />
          )}

          {provEntries.length > 0 && (
            <div className="flex flex-wrap gap-1.5 text-data">
              {provEntries.map(([k, v]) => (
                <StatusPill key={k} tone={k === "LIVE" ? "profit" : "warn"}>
                  {k}: {formatNumber(v, 0)}
                </StatusPill>
              ))}
            </div>
          )}

          {backtest.status.toUpperCase() === "INSUFFICIENT_DATA" && (
            <NoticeBanner
              tone="warning"
              message={
                backtest.message ??
                "Insufficient LIVE recorded history for a statistically meaningful backtest (fewer than 30 settled evaluations)."
              }
            />
          )}

          {(backtest.evPredictedInr !== null || backtest.evRealisedInr !== null) && (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 rounded border border-terminal-border bg-terminal-bg p-3 text-xs tabular-nums">
              <div>
                <span className="block text-data text-terminal-muted">Mean Predicted EV / lot</span>
                <strong className="font-mono">
                  {backtest.evPredictedInr !== null ? formatInr(backtest.evPredictedInr, 2, { signed: true }) : "—"}
                </strong>
              </div>
              <div>
                <span className="block text-data text-terminal-muted">Mean Realised P&amp;L / lot</span>
                <strong className={`font-mono ${(backtest.evRealisedInr ?? 0) >= 0 ? "text-profit" : "text-loss"}`}>
                  {backtest.evRealisedInr !== null ? formatInr(backtest.evRealisedInr, 2, { signed: true }) : "—"}
                </strong>
              </div>
              <div>
                <span className="block text-data text-terminal-muted">Data source</span>
                <strong className="font-mono text-data">{humanise(backtest.dataSource)}</strong>
              </div>
            </div>
          )}

          {backtest.folds.length > 0 && (
            <Table caption="Backtest folds by expiry" className="min-w-[680px]">
              <TableHead>
                <Tr>
                  <Th scope="col">Fold</Th>
                  <Th scope="col">Expiry</Th>
                  <Th scope="col">n</Th>
                  <Th scope="col">Win rate</Th>
                  <Th scope="col">Mean R</Th>
                  <Th scope="col">Mean P&amp;L</Th>
                  <Th scope="col">Predicted POP</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {backtest.folds.map((f, i) => (
                  <Tr key={`${f.fold}-${i}`}>
                    <Th scope="row" className="font-medium text-terminal-text">{f.fold}</Th>
                    <Td className="font-mono tabular-nums">{f.expiryDate ?? "—"}</Td>
                    <Td className="font-mono tabular-nums">{f.n !== null ? formatNumber(f.n, 0) : "—"}</Td>
                    <Td className="font-mono tabular-nums">{f.winRatePct !== null ? `${formatNumber(f.winRatePct, 1)}%` : "—"}</Td>
                    <Td className="font-mono tabular-nums">{f.meanR !== null ? formatNumber(f.meanR, 2) : "—"}</Td>
                    <Td className={`font-mono tabular-nums ${(f.meanPnlInr ?? 0) >= 0 ? "text-profit" : "text-loss"}`}>
                      {f.meanPnlInr !== null ? formatInr(f.meanPnlInr, 0, { signed: true }) : "—"}
                    </Td>
                    <Td className="font-mono tabular-nums">{f.predictedPopPct !== null ? `${formatNumber(f.predictedPopPct, 1)}%` : "—"}</Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          )}

          {backtest.buckets.some((b) => (b.n ?? 0) > 0) && (
            <Table caption="Backtest POP calibration buckets" className="min-w-[520px]">
              <TableHead>
                <Tr>
                  <Th scope="col">POP bucket</Th>
                  <Th scope="col">n</Th>
                  <Th scope="col">Realised win rate</Th>
                  <Th scope="col">Mean predicted POP</Th>
                  <Th scope="col">Brier</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {backtest.buckets.map((b) => (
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
          )}

          {backtest.caveats.length > 0 && (
            <div className="rounded border border-warn-border bg-warn-bg px-3 py-2 text-data text-warn">
              <p className="font-semibold">Caveats</p>
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {backtest.caveats.map((caveat, i) => <li key={i}>{caveat}</li>)}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
