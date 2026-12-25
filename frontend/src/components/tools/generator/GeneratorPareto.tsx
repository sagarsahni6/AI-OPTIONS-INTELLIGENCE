"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import { paretoScale, type GeneratorCandidate, type ParetoPointModel } from "@/components/tools/generatorData";
import { formatInr, formatNumber } from "@/lib/format";

export function GeneratorPareto({
  points,
  candidates,
  popTargetPct,
  selectedCandidateId,
  onSelectCandidate,
}: {
  points: ParetoPointModel[];
  candidates: GeneratorCandidate[];
  popTargetPct: number;
  selectedCandidateId: string | null;
  onSelectCandidate: (candidateId: string) => void;
}) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const [wrapWidth, setWrapWidth] = useState(560);
  const [hoveredId, setHoveredId] = useState<string | null>(null);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      const wdt = entries[0]?.contentRect.width;
      if (wdt && wdt > 0) setWrapWidth(wdt);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const scale = useMemo(() => paretoScale(points), [points]);
  const byId = useMemo(
    () => new Map(candidates.map((c) => [c.candidateId, c])),
    [candidates]
  );

  const w = 620;
  const h = 290;
  const padL = 56;
  const padR = 20;
  const padT = 18;
  const padB = 42;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;
  const toX = (plotX: number) => padL + plotX * plotW;
  const toY = (plotY: number) => padT + plotY * plotH;
  const zeroY = toY(1 - (0 - scale.yMin) / Math.max(1e-9, scale.yMax - scale.yMin));
  const targetX = toX((popTargetPct - scale.xMin) / Math.max(1e-9, scale.xMax - scale.xMin));
  const renderScale = wrapWidth / w;
  const axisFont = Math.min(16, Math.max(10, 10.5 / Math.max(renderScale, 0.25)));
  const actionableCount = points.filter((p) => p.actionable).length;
  const hoveredCand = hoveredId ? byId.get(hoveredId) : null;

  return (
    <div ref={wrapRef} className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-data text-terminal-secondary">
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          <span className="inline-flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full bg-profit-solid" aria-hidden="true" />
            Actionable ({actionableCount})
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-flex h-2.5 w-2.5 items-center justify-center rounded-full border border-terminal-muted text-terminal-muted"
              aria-hidden="true"
            >
              ×
            </span>
            Not actionable ({points.length - actionableCount})
          </span>
          <span>Click a point to open its Detail Drawer.</span>
        </div>
        {hoveredCand && (
          <div className="rounded border border-info-border bg-info-bg px-2.5 py-1 font-mono text-data text-info tabular-nums">
            {hoveredCand.label}
            {hoveredCand.expiryDate ? ` · ${hoveredCand.expiryDate}` : ""} · POP{" "}
            {hoveredCand.pop.popRankPct !== null ? `${formatNumber(hoveredCand.pop.popRankPct, 1)}%` : "n/a"} · EV{" "}
            {hoveredCand.ev.evPerLotInr !== null ? formatInr(hoveredCand.ev.evPerLotInr, 0, { signed: true }) : "n/a"}
          </div>
        )}
      </div>
      <svg
        role="img"
        aria-label={`Interactive Pareto scatter of ${points.length} candidates: POP rank percent vs EV ratio. ${actionableCount} actionable.`}
        viewBox={`0 0 ${w} ${h}`}
        className="w-full select-none rounded-md border border-terminal-border bg-terminal-bg"
        style={{ height: "auto", minHeight: 210 }}
      >
        {scale.yTicks.map((t) => {
          const y = toY(1 - (t - scale.yMin) / Math.max(1e-9, scale.yMax - scale.yMin));
          return (
            <g key={`y-${t}`}>
              <line x1={padL} y1={y} x2={w - padR} y2={y} className="stroke-terminal-border" strokeWidth={0.75} />
              <text x={padL - 6} y={y + 3} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">
                {formatNumber(t, 2)}
              </text>
            </g>
          );
        })}
        {scale.xTicks.map((t) => {
          const x = toX((t - scale.xMin) / Math.max(1e-9, scale.xMax - scale.xMin));
          return (
            <g key={`x-${t}`}>
              <line x1={x} y1={padT} x2={x} y2={padT + plotH} className="stroke-terminal-border" strokeWidth={0.5} />
              <text x={x} y={padT + plotH + axisFont + 4} textAnchor="middle" fontSize={axisFont} className="fill-terminal-muted font-mono">
                {formatNumber(t, 0)}%
              </text>
            </g>
          );
        })}
        {/* Target POP vertical dashed guide */}
        {targetX >= padL && targetX <= w - padR && (
          <g>
            <line
              x1={targetX}
              y1={padT}
              x2={targetX}
              y2={padT + plotH}
              strokeDasharray="4 3"
              className="stroke-info"
              strokeWidth={1.25}
            />
            <text x={targetX + 4} y={padT + 12} fontSize={axisFont - 1} className="fill-info font-mono">
              Target {formatNumber(popTargetPct, 0)}%
            </text>
          </g>
        )}
        <line x1={padL} y1={zeroY} x2={w - padR} y2={zeroY} className="stroke-terminal-muted" strokeWidth={1.25} />
        <text x={w - padR} y={zeroY - 4} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">
          EV ratio 0
        </text>
        <text
          x={padL + plotW / 2}
          y={h - 4}
          textAnchor="middle"
          fontSize={axisFont}
          className="fill-terminal-text font-mono font-semibold"
        >
          POP rank %
        </text>
        <text
          x={14}
          y={padT + plotH / 2}
          textAnchor="middle"
          fontSize={axisFont}
          className="fill-terminal-text font-mono font-semibold"
          transform={`rotate(-90 14 ${padT + plotH / 2})`}
        >
          EV ratio
        </text>
        {points.map((p) => {
          const plot = scale.toPlot(p);
          const cx = toX(plot.x);
          const cy = toY(plot.y);
          const cand = byId.get(p.candidateId);
          const clickable = Boolean(cand);
          const isSelected = selectedCandidateId === p.candidateId;
          const rankLabel = cand?.rank !== null && cand?.rank !== undefined ? `#${cand.rank}` : "";
          const title = `${cand ? cand.label : "Candidate"}${rankLabel ? ` (${rankLabel})` : ""}: POP rank ${formatNumber(p.popRankPct, 1)}%, EV ratio ${formatNumber(p.evRatio, 3)}, ${p.actionable ? "actionable" : "not actionable"}`;
          return (
            <g
              key={p.candidateId || `${p.popRankPct}-${p.evRatio}`}
              className={clickable ? "cursor-pointer" : undefined}
              onMouseEnter={() => clickable && setHoveredId(p.candidateId)}
              onMouseLeave={() => setHoveredId(null)}
              onClick={() => clickable && onSelectCandidate(p.candidateId)}
              onKeyDown={(e) => {
                if (clickable && (e.key === "Enter" || e.key === " ")) {
                  e.preventDefault();
                  onSelectCandidate(p.candidateId);
                }
              }}
            >
              {isSelected && (
                <circle cx={cx} cy={cy} r={11} className="fill-none stroke-info" strokeWidth={2} />
              )}
              <circle
                cx={cx}
                cy={cy}
                r={isSelected ? 8 : 7}
                tabIndex={clickable ? 0 : -1}
                role={clickable ? "button" : "img"}
                aria-label={title}
                className={
                  p.actionable
                    ? "fill-profit stroke-terminal-panel focus:outline-none"
                    : "fill-terminal-surface stroke-terminal-muted focus:outline-none"
                }
                strokeWidth={1.5}
              >
                <title>{title}</title>
              </circle>
              {!p.actionable && (
                <g aria-hidden="true" className="stroke-terminal-muted" strokeWidth={1.5}>
                  <line x1={cx - 4} y1={cy - 4} x2={cx + 4} y2={cy + 4} />
                  <line x1={cx - 4} y1={cy + 4} x2={cx + 4} y2={cy - 4} />
                </g>
              )}
              {rankLabel && (
                <text
                  x={cx + 10}
                  y={cy + 3}
                  fontSize={axisFont}
                  className="fill-terminal-text font-mono font-semibold"
                  aria-hidden="true"
                >
                  {rankLabel}
                </text>
              )}
            </g>
          );
        })}
      </svg>
    </div>
  );
}
