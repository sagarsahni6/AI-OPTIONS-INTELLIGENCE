"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { Activity, Bot, ChevronDown, ChevronUp, Play, RotateCcw, Save, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import {
  Button,
  NoticeBanner,
  PageHeader,
  PanelError,
  PayoffRiskStrip,
  SkeletonRows,
  StaleChip,
  StatusPill,
  pnlTone,
  type NoticeTone,
} from "@/components/common/TerminalUI";
import { TickValue } from "@/components/common/ui";
import { useKillSwitch } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { ApiError, apiRequest, getStoredAccessToken, subscribeAuthChanges } from "@/lib/api";
import { describeActionFailure, isOutcomeUnknownError } from "@/lib/outcomes";
import { formatInr } from "@/lib/format";
import type { MarketSessionStatus } from "@/types/trading";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";

interface PaperAccount {
  initial_capital_inr: string;
  cash_balance_inr: string;
  reserved_margin_inr: string;
  available_funds_inr: string;
  realized_pnl_inr: string;
  unrealized_pnl_inr?: string;
  net_pnl_inr?: string;
  open_positions_count?: number;
  total_charges_inr: string;
}

interface PaperOrderRow {
  id: string;
  trading_symbol: string;
  side: string;
  order_type: string;
  quantity: number;
  filled_quantity: number;
  average_fill_price: string | null;
  status: string;
  created_at: string;
}

interface PaperPositionRow {
  id: string;
  basket_id?: string | null;
  strategy_code?: string | null;
  holding_mode?: string;
  trading_symbol: string;
  side: string;
  quantity: number;
  initial_quantity?: number | null;
  lot_size?: number;
  partial_exit_taken?: boolean;
  adjustment_count?: number;
  average_entry_price: string;
  current_price: string;
  initial_stop_loss_price?: string | null;
  stop_loss_price: string | null;
  target_price: string | null;
  trailing_sl_pct?: string | null;
  breakeven_triggered?: boolean;
  realized_pnl_inr?: string;
  unrealized_pnl_inr: string;
  status: string;
  exit_reason?: string | null;
  opened_at?: string;
  closed_at?: string | null;
}

interface AutoTradeActionItem {
  instrument: string;
  strategy_code: string;
  source: string;
  score_pct: number;
  status: string;
  reason: string;
  ts_utc: string;
  ts_ist: string;
}

type LotSizingMode = "FIXED_1_LOT" | "RISK_BUDGET" | "CONFIDENCE_SCALED";

interface AutoTradeConfigPayload {
  enabled: boolean;
  min_confidence: number;
  allow_ai_signals: boolean;
  allow_strategy_signals: boolean;
  holding_mode: "INTRADAY" | "SWING";
  max_trades_per_scan: number;
  require_ai_alignment: boolean;
  paper_research_mode?: boolean;
  min_reward_to_risk: number;
  min_liquidity_score: number;
  lot_sizing_mode: LotSizingMode;
  max_lots_per_trade: number;
  max_daily_auto_trades: number;
  cooldown_minutes: number;
  drawdown_pause_pct: number;
  trailing_sl_pct: number;
  auto_exit_on_time_stop: boolean;
  auto_exit_on_ai_reversal: boolean;
  avoid_opening_closing_window: boolean;
  partial_scale_out_enabled?: boolean;
  auto_roll_untested_wings?: boolean;
  avoid_midday_chop_ist?: boolean;
  max_correlated_positions?: number;
  enable_vix_kelly_sizing?: boolean;
  scan_watchlist: string[];
}

const CORE_DEFAULT_WATCHLIST = [
  "NIFTY",
  "BANKNIFTY",
  "FINNIFTY",
  "RELIANCE",
  "TCS",
  "HDFCBANK",
  "INFY",
  "ICICIBANK",
] as const;

const NIFTY_50_STOCKS = [
  "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
  "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
  "CIPLA", "COALINDIA", "DRREDDY", "EICHERMOT", "ETERNAL",
  "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE", "HINDALCO",
  "HINDUNILVR", "ICICIBANK", "ITC", "INFY", "INDIGO",
  "JSWSTEEL", "JIOFIN", "KOTAKBANK", "LT", "M&M",
  "MARUTI", "MAXHEALTH", "NTPC", "NESTLEIND", "ONGC",
  "POWERGRID", "RELIANCE", "SBILIFE", "SHRIRAMFIN", "SBIN",
  "SUNPHARMA", "TCS", "TATACONSUM", "TMPV", "TATASTEEL",
  "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
] as const;

function parseWatchlistText(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const token of raw.split(/[\s,]+/)) {
    const sym = token.trim().toUpperCase();
    if (sym && !seen.has(sym)) {
      seen.add(sym);
      out.push(sym);
      if (out.length >= 75) break;
    }
  }
  return out;
}

function numOrNull(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** Signed P&L with a directional arrow so meaning is never colour-only (M10). */
function SignedPnl({ value }: { value: string | number | null | undefined }) {
  const n = numOrNull(value);
  if (n === null) return <span className="text-terminal-muted">Unavailable</span>;
  const arrow = n > 0 ? "▲" : n < 0 ? "▼" : "●";
  return (
    <TickValue value={n} className={`font-semibold tabular-nums ${pnlTone(n)}`}>
      <span aria-hidden="true">{arrow} </span>
      {formatInr(n, 2, { signed: true })}
    </TickValue>
  );
}

function distancePct(price: number | null, ref: number | null): string {
  if (price === null || ref === null || ref === 0) return "—";
  const pct = ((price - ref) / ref) * 100;
  return `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function formatTsIst(iso?: string | null): string {
  if (!iso) return "—";
  const ms = new Date(iso).getTime();
  if (!Number.isFinite(ms)) return iso;
  return `${new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(new Date(ms))} IST`;
}

function orderStatusTone(status: string): "profit" | "loss" | "warn" | "info" | "neutral" {
  if (status === "FILLED" || status === "COMPLETE") return "profit";
  if (status === "REJECTED" || status === "CANCELLED") return "loss";
  if (status === "PARTIAL") return "warn";
  if (status === "OPEN" || status === "SUBMITTED" || status === "PENDING") return "info";
  return "neutral";
}

interface TicketQuote {
  ltp: number | null;
  lotSize: number | null;
  tickSize: number | null;
  atMs: number;
}

type PositionConfirm =
  | { kind: "exit"; position: PaperPositionRow }
  | { kind: "basket"; position: PaperPositionRow }
  | { kind: "scale"; position: PaperPositionRow }
  | { kind: "roll"; position: PaperPositionRow };

interface AutoTradeDiagnostics {
  open_positions: number;
  max_positions: number;
  daily_auto_trades: number;
  max_daily_auto_trades: number;
  available_funds_inr: string;
  reserved_margin_inr: string;
  risk_budget_per_trade_inr: string;
  drawdown_used_pct: number;
  drawdown_pause_pct: number;
  consecutive_losses: number;
  active_cooldowns: Record<string, number>;
  kill_switch_active: boolean;
}

interface AutoTradeStatus {
  scan_in_progress?: boolean;
  trading_mode: string;
  live_execution_enabled: boolean;
  broker_adapter: string;
  paper_mode_active: boolean;
  market_session?: MarketSessionStatus;
  config: AutoTradeConfigPayload;
  last_run_ist?: string | null;
  last_summary?: string | null;
  recent_actions: AutoTradeActionItem[];
  diagnostics?: AutoTradeDiagnostics;
}

const OUTCOME_BADGE_STYLES: Record<string, string> = {
  EXECUTED: "bg-profit-bg border-profit-border text-profit",
  TIME_STOP_EXPIRED: "bg-info-bg border-info-border text-info",
  AI_REVERSAL_EXIT: "bg-violet-bg border-violet-border text-violet",
  PARTIAL_SCALE_OUT: "bg-profit-bg border-profit-border text-profit",
  WING_ROLLED: "bg-info-bg border-info-border text-info",
  SKIPPED_CORRELATION_CAP: "bg-warn-bg border-warn-border text-warn",
  SKIPPED_MIDDAY_CHOP: "bg-warn-bg border-warn-border text-warn",
  LIFECYCLE_EXIT: "bg-info-bg border-info-border text-info",
  SKIPPED_AI_VETO: "bg-loss-bg border-loss-border text-loss",
  SKIPPED_BIAS_CONFLICT: "bg-loss-bg border-loss-border text-loss",
  SKIPPED_RISK: "bg-loss-bg border-loss-border text-loss",
  SKIPPED_DRAWDOWN_GUARD: "bg-loss-bg border-loss-border text-loss",
  SKIPPED_KILL_SWITCH: "bg-loss-bg border-loss-border text-loss",
};

export default function PaperTradingPage() {
  const [account, setAccount] = useState<PaperAccount | null>(null);
  const [orders, setOrders] = useState<PaperOrderRow[]>([]);
  const [positions, setPositions] = useState<PaperPositionRow[]>([]);
  const [autoStatus, setAutoStatus] = useState<AutoTradeStatus | null>(null);
  const [autoEnabled, setAutoEnabled] = useState(false);
  const [autoMinConf, setAutoMinConf] = useState("65"); // paper default, overwritten by saved config
  const [autoAi, setAutoAi] = useState(true);
  const [autoStrat, setAutoStrat] = useState(true);
  const [autoHolding, setAutoHolding] = useState<"INTRADAY" | "SWING">("INTRADAY");
  const [autoLotMode, setAutoLotMode] = useState<LotSizingMode>("CONFIDENCE_SCALED");
  const [autoMaxLots, setAutoMaxLots] = useState("2");
  const [autoMaxPerScan, setAutoMaxPerScan] = useState("2");
  const [autoMaxDaily, setAutoMaxDaily] = useState("8");
  const [autoMinRr, setAutoMinRr] = useState("1.2");
  const [autoMinLiq, setAutoMinLiq] = useState("25");
  const [autoTrailPct, setAutoTrailPct] = useState("15");
  const [autoCooldownMin, setAutoCooldownMin] = useState("15");
  const [autoDdPausePct, setAutoDdPausePct] = useState("60");
  const [autoRequireAiAlign, setAutoRequireAiAlign] = useState(false); // paper: AI advisory by default
  const [autoPaperResearch, setAutoPaperResearch] = useState(false);
  const [autoTimeStop, setAutoTimeStop] = useState(true);
  const [autoAiReversal, setAutoAiReversal] = useState(true);
  const [autoSessionGuard, setAutoSessionGuard] = useState(true);
  const [autoPartialScaleOut, setAutoPartialScaleOut] = useState(true);
  const [autoRollWings, setAutoRollWings] = useState(false);
  const [autoMiddayChop, setAutoMiddayChop] = useState(false);
  const [autoVixKelly, setAutoVixKelly] = useState(true);
  const [autoMaxCorr, setAutoMaxCorr] = useState("1");
  const [autoWatchlistText, setAutoWatchlistText] = useState(
    "NIFTY, BANKNIFTY, FINNIFTY, RELIANCE, TCS, HDFCBANK, INFY, ICICIBANK"
  );
  const [showAdvancedAuto, setShowAdvancedAuto] = useState(false);
  const [autoBusy, setAutoBusy] = useState(false);
  const [symbol, setSymbol] = useState("");
  const [orderSide, setOrderSide] = useState<"BUY" | "SELL">("BUY");
  const [orderType, setOrderType] = useState<"MARKET" | "LIMIT">("MARKET");
  const [lots, setLots] = useState("1");
  const [limitPrice, setLimitPrice] = useState("");
  const [holdingMode, setHoldingMode] = useState<"INTRADAY" | "SWING">("INTRADAY");
  const [stopLoss, setStopLoss] = useState("");
  const [target, setTarget] = useState("");
  const [trailingSlPct, setTrailingSlPct] = useState("");
  const [ticketQuote, setTicketQuote] = useState<TicketQuote | null>(null);
  const [ticketQuoteError, setTicketQuoteError] = useState<string | null>(null);
  const [watchlistSymbols, setWatchlistSymbols] = useState<string[]>([]);
  const [noticeTone, setNoticeTone] = useState<NoticeTone>("info");
  const [lastSyncedMs, setLastSyncedMs] = useState<number | null>(null);
  const [resetConfirm, setResetConfirm] = useState(false);
  const [posConfirm, setPosConfirm] = useState<PositionConfirm | null>(null);
  const [rowBusyId, setRowBusyId] = useState<string | null>(null);
  const [posTab, setPosTab] = useState<"open" | "closed">("open");
  const [autoExpanded, setAutoExpanded] = useState(false);
  const [autoErrors, setAutoErrors] = useState<string[]>([]);
  const killSwitch = useKillSwitch();
  const [ready, setReady] = useState(false);
  const [authRequired, setAuthRequired] = useState(false);
  const [busy, setBusy] = useState(false);
  const [uncertainTicket, setUncertainTicket] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const autoFormSyncedRef = useRef(false);
  const refreshInFlightRef = useRef(false);
  const pendingRefreshRef = useRef(false);
  const symbolSeededRef = useRef(false);

  const syncAutoForm = useCallback((cfg: AutoTradeConfigPayload) => {
    setAutoEnabled(cfg.enabled);
    setAutoMinConf(String(cfg.min_confidence));
    setAutoAi(cfg.allow_ai_signals);
    setAutoStrat(cfg.allow_strategy_signals);
    setAutoHolding(cfg.holding_mode);
    setAutoLotMode(cfg.lot_sizing_mode || "CONFIDENCE_SCALED");
    setAutoMaxLots(String(cfg.max_lots_per_trade ?? 2));
    setAutoMaxPerScan(String(cfg.max_trades_per_scan ?? 2));
    setAutoMaxDaily(String(cfg.max_daily_auto_trades ?? 8));
    setAutoMinRr(String(cfg.min_reward_to_risk ?? 1.2));
    setAutoMinLiq(String(cfg.min_liquidity_score ?? 25));
    setAutoTrailPct(String(cfg.trailing_sl_pct ?? 15));
    setAutoCooldownMin(String(cfg.cooldown_minutes ?? 15));
    setAutoDdPausePct(String(cfg.drawdown_pause_pct ?? 60));
    setAutoRequireAiAlign(cfg.require_ai_alignment ?? true);
    setAutoPaperResearch(cfg.paper_research_mode ?? false);
    setAutoTimeStop(cfg.auto_exit_on_time_stop ?? true);
    setAutoAiReversal(cfg.auto_exit_on_ai_reversal ?? true);
    setAutoSessionGuard(cfg.avoid_opening_closing_window ?? true);
    setAutoPartialScaleOut(cfg.partial_scale_out_enabled ?? true);
    setAutoRollWings(cfg.auto_roll_untested_wings ?? false);
    setAutoMiddayChop(cfg.avoid_midday_chop_ist ?? false);
    setAutoVixKelly(cfg.enable_vix_kelly_sizing ?? true);
    setAutoMaxCorr(String(cfg.max_correlated_positions ?? 1));
    if (Array.isArray(cfg.scan_watchlist) && cfg.scan_watchlist.length > 0) {
      setAutoWatchlistText(cfg.scan_watchlist.join(", "));
    }
    autoFormSyncedRef.current = true;
  }, []);

  const refresh = useCallback(async (includeChain = false, signal?: AbortSignal) => {
    if (!getStoredAccessToken()) {
      setAuthRequired(true);
      setReady(false);
      setSyncError(null);
      setNotice("Sign in required to simulate trades or view Paper Trading status.");
      return;
    }
    if (signal?.aborted) return;
    if (refreshInFlightRef.current) {
      if (includeChain) {
        pendingRefreshRef.current = true;
      }
      return;
    }
    refreshInFlightRef.current = true;
    try {
      const results = await Promise.allSettled([
        apiRequest<PaperAccount>("/paper/account", { signal }),
        apiRequest<PaperOrderRow[]>("/paper/orders", { signal }),
        apiRequest<PaperPositionRow[]>("/paper/positions", { signal }),
        apiRequest<AutoTradeStatus>("/paper/auto-trade/status", { signal }),
      ]);

      if (signal?.aborted) return;
      const rejected = results.filter((r): r is PromiseRejectedResult => r.status === "rejected");
      const authFailed =
        !getStoredAccessToken() ||
        rejected.some((r) => r.reason instanceof ApiError && r.reason.status === 401);

      if (authFailed) {
        setAuthRequired(true);
        setReady(false);
        setSyncError(null);
        setNotice("Your session expired. Sign in again to access Paper Trading.");
        return;
      }

      setAuthRequired(false);
      const [accRes, ordsRes, possRes, autoRes] = results;
      if (accRes.status === "fulfilled") setAccount(accRes.value);
      if (ordsRes.status === "fulfilled") setOrders(ordsRes.value);
      if (possRes.status === "fulfilled") setPositions(possRes.value);
      if (autoRes.status === "fulfilled") {
        setAutoStatus(autoRes.value);
        if (!autoFormSyncedRef.current) {
          syncAutoForm(autoRes.value.config);
        }
      }

      if (rejected.length === results.length) {
        const firstErr = rejected[0]?.reason;
        if (!(firstErr instanceof ApiError && firstErr.code === "ABORTED")) {
          setSyncError(firstErr instanceof Error ? firstErr.message : "Failed to load paper trading state");
        }
      } else if (rejected.length > 0) {
        // Partial sync: name the failed sources and keep the older
        // stamp — one success must not freshen the whole page (M1).
        const failedNames = [
          accRes.status === "rejected" ? "account" : null,
          ordsRes.status === "rejected" ? "orders" : null,
          possRes.status === "rejected" ? "positions" : null,
          autoRes.status === "rejected" ? "auto-trader status" : null,
        ].filter(Boolean);
        setSyncError(`Partial sync — ${failedNames.join(", ")} failed to refresh; their figures below may be stale.`);
        setReady(true);
      } else {
        setSyncError(null);
        setLastSyncedMs(Date.now());
        setReady(true);
      }

      if (includeChain && !symbolSeededRef.current && !signal?.aborted) {
        void apiRequest<{
          strikes: Array<{
            is_atm: boolean;
            CE?: { trading_symbol: string; ltp: string; ask_price: string | null };
          }>;
        }>("/market/options/chain?underlying=NIFTY", { signal })
          .then((chain) => {
            if (signal?.aborted) return;
            const atm = chain?.strikes.find((s) => s.is_atm);
            if (atm?.CE?.trading_symbol) {
              symbolSeededRef.current = true;
              setSymbol((prev) => prev || atm.CE!.trading_symbol);
              // Seed only the symbol. SL/target are never silently prefilled:
              // the ticket shows an explicit, editable suggestion from LTP.
            }
          })
          .catch(() => {
            // Optional ATM symbol seed: surface it on the ticket instead of failing silently.
            setTicketQuoteError("ATM symbol seed unavailable — type a trading manually.");
          });
      }
    } finally {
      refreshInFlightRef.current = false;
      if (pendingRefreshRef.current) {
        pendingRefreshRef.current = false;
        void refresh(false);
      }
    }
  }, [syncAutoForm]);

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(
    () => (posChannel ? [posChannel, "market:quotes"] : ["market:quotes"]),
    [posChannel]
  );
  const { connected: wsConnected } = useLiveStream(streamChannels, {
    onMessage: useCallback(
      (msg: LiveStreamMessage) => {
        if (msg.channel === "market:quotes" && msg.event_type === "QUOTE_UPDATE") {
          const p = msg.payload;
          const sym = typeof p.trading_symbol === "string" ? p.trading_symbol.toUpperCase() : "";
          const und = typeof p.underlying_name === "string" ? p.underlying_name.toUpperCase() : "";
          const ltp = Number(p.ltp);
          if (!Number.isFinite(ltp) || ltp <= 0 || (!sym && !und)) return;

          setPositions((prev) => {
            let changed = false;
            const next = prev.map((pos) => {
              if (pos.status !== "OPEN") return pos;
              const pSym = pos.trading_symbol.toUpperCase();
              const match = (sym && pSym === sym) || (und && (pSym === und || pSym === `${und}-EQ`));
              if (!match) return pos;
              changed = true;
              const avg = Number(pos.average_entry_price);
              const mtm =
                pos.side.toUpperCase() === "BUY"
                  ? (ltp - avg) * pos.quantity
                  : (avg - ltp) * pos.quantity;
              return {
                ...pos,
                current_price: ltp.toFixed(2),
                unrealized_pnl_inr: mtm.toFixed(2),
              };
            });
            if (!changed) return prev;
            const totalUnrealized = next
              .filter((r) => r.status === "OPEN")
              .reduce((acc, r) => acc + (Number(r.unrealized_pnl_inr) || 0), 0);
            setAccount((acc) =>
              acc
                ? {
                    ...acc,
                    unrealized_pnl_inr: totalUnrealized.toFixed(2),
                    net_pnl_inr: (Number(acc.realized_pnl_inr || 0) + totalUnrealized).toFixed(2),
                  }
                : acc
            );
            setLastSyncedMs(Date.now());
            return next;
          });
          return;
        }

        if (isUserPositionsChannel(msg.channel)) {
          const p = msg.payload;
          const mtmList = Array.isArray(p.paper_mtm)
            ? (p.paper_mtm as Array<{
                id: string;
                current_price: string;
                unrealized_pnl_inr: string;
              }>)
            : [];
          if (mtmList.length > 0) {
            const byId = new Map(mtmList.map((m) => [m.id, m]));
            setPositions((prev) => {
              const next = prev.map((pos) => {
                const upd = byId.get(pos.id);
                return upd
                  ? {
                      ...pos,
                      current_price: upd.current_price,
                      unrealized_pnl_inr: upd.unrealized_pnl_inr,
                    }
                  : pos;
              });
              const totalUnrealized = next
                .filter((r) => r.status === "OPEN")
                .reduce((acc, r) => acc + (Number(r.unrealized_pnl_inr) || 0), 0);
              setAccount((acc) =>
                acc
                  ? {
                      ...acc,
                      unrealized_pnl_inr: totalUnrealized.toFixed(2),
                      net_pnl_inr: (Number(acc.realized_pnl_inr || 0) + totalUnrealized).toFixed(2),
                    }
                  : acc
              );
              return next;
            });
            setLastSyncedMs(Date.now());
          }
          const closedList = Array.isArray(p.paper_closed) ? p.paper_closed : [];
          if (closedList.length > 0) {
            if (refreshInFlightRef.current) {
              pendingRefreshRef.current = true;
            } else {
              void refresh(false);
            }
          }
        }
      },
      [refresh]
    ),
  });

  useEffect(() => {
    const controller = new AbortController();
    void refresh(true, controller.signal);
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      if (refreshInFlightRef.current) return;
      void refresh(!symbolSeededRef.current, controller.signal);
    }, wsConnected ? 20000 : 10000);
    const unsub = subscribeAuthChanges(() => {
      if (getStoredAccessToken()) {
        setAuthRequired(false);
        setNotice(null);
        void refresh(true, controller.signal);
      } else {
        setAuthRequired(true);
        setReady(false);
      }
    });
    return () => {
      window.clearInterval(timer);
      unsub();
    };
  }, [refresh, wsConnected]);

  // Symbol suggestions: watchlist API (underlyings) + open positions + NIFTY 50.
  useEffect(() => {
    if (!getStoredAccessToken()) return;
    let cancelled = false;
    apiRequest<Array<{ trading_symbol?: string; underlying_name?: string }>>("/market/watchlist")
      .then((rows) => {
        if (cancelled) return;
        const syms = rows
          .map((r) => r.trading_symbol || r.underlying_name || "")
          .filter(Boolean);
        setWatchlistSymbols(Array.from(new Set(syms)));
      })
      .catch(() => {
        if (!cancelled) {
          setWatchlistSymbols([]);
          setTicketQuoteError("Watchlist suggestions unavailable — symbol entry still works.");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [authRequired]);

  // Reference quote for ticket validation (LTP, lot size, tick).
  useEffect(() => {
    const sym = symbol.trim().toUpperCase();
    if (!sym || sym.length < 2 || !getStoredAccessToken()) {
      setTicketQuote(null);
      setTicketQuoteError(null);
      return;
    }
    const timer = window.setTimeout(() => {
      apiRequest<{ ltp?: number | string; lot_size?: number; tick_size?: number | string }>(
        `/market/quotes?symbol=${encodeURIComponent(sym)}`
      )
        .then((q) => {
          setTicketQuote({
            ltp: numOrNull(q.ltp),
            lotSize: q.lot_size && q.lot_size > 0 ? q.lot_size : null,
            tickSize: numOrNull(q.tick_size),
            atMs: Date.now(),
          });
          setTicketQuoteError(null);
        })
        .catch((err) => {
          setTicketQuote(null);
          setTicketQuoteError(
            err instanceof Error ? err.message : "Quote unavailable for this symbol"
          );
        });
    }, 400);
    return () => window.clearTimeout(timer);
  }, [symbol]);

  const ticketLtp = ticketQuote?.ltp ?? null;
  const ticketEntryRef =
    orderType === "LIMIT" ? numOrNull(limitPrice) : ticketLtp;
  const ticketSl = numOrNull(stopLoss);
  const ticketTgt = numOrNull(target);
  const ticketLots = numOrNull(lots);
  const ticketQty =
    ticketLots !== null && ticketQuote?.lotSize ? ticketLots * ticketQuote.lotSize : null;

  const ticketErrors: string[] = [];
  if (!symbol.trim()) ticketErrors.push("Enter a trading symbol.");
  if (ticketLots === null || !Number.isInteger(ticketLots) || ticketLots < 1 || ticketLots > 20) {
    ticketErrors.push("Lots must be a whole number between 1 and 20.");
  }
  if (orderType === "LIMIT" && (ticketEntryRef === null || ticketEntryRef <= 0)) {
    ticketErrors.push("Enter a limit price greater than ₹0 for LIMIT order.");
  }
  if (ticketSl !== null && ticketSl <= 0) ticketErrors.push("Stop-loss must be greater than ₹0.");
  if (ticketTgt !== null && ticketTgt <= 0) ticketErrors.push("Target must be greater than ₹0.");
  if (ticketEntryRef !== null && ticketEntryRef > 0) {
    if (orderSide === "BUY") {
      if (ticketSl !== null && ticketSl >= ticketEntryRef) {
        ticketErrors.push(
          `For a BUY, stop-loss must be below the entry reference ${formatInr(ticketEntryRef)} (SL ${formatInr(ticketSl)} would exit immediately).`
        );
      }
      if (ticketTgt !== null && ticketTgt <= ticketEntryRef) {
        ticketErrors.push(
          `For a BUY, target must be above the entry reference ${formatInr(ticketEntryRef)}.`
        );
      }
    } else {
      if (ticketSl !== null && ticketSl <= ticketEntryRef) {
        ticketErrors.push(
          `For a SELL, stop-loss must be above the entry reference ${formatInr(ticketEntryRef)} (SL ${formatInr(ticketSl)} would exit immediately).`
        );
      }
      if (ticketTgt !== null && ticketTgt >= ticketEntryRef) {
        ticketErrors.push(
          `For a SELL, target must be below the entry reference ${formatInr(ticketEntryRef)}.`
        );
      }
    }
  } else if (orderType === "MARKET" && symbol.trim()) {
    ticketErrors.push("LTP unavailable — SL/target ordering cannot be verified for a MARKET order yet.");
  }
  const trailNum = numOrNull(trailingSlPct);
  if (trailingSlPct.trim() && (trailNum === null || trailNum <= 0 || trailNum > 50)) {
    ticketErrors.push("Trailing SL % must be between 0 and 50.");
  }
  const ticketTick = ticketQuote?.tickSize ?? null;
  const tickWarnings: string[] = [];
  if (ticketTick && ticketTick > 0) {
    const offTick = (v: number | null) =>
      v !== null && Math.abs(v / ticketTick - Math.round(v / ticketTick)) > 0.001;
    if (offTick(ticketSl)) tickWarnings.push(`Stop-loss is not aligned to the ${ticketTick} tick size.`);
    if (offTick(ticketTgt)) tickWarnings.push(`Target is not aligned to the ${ticketTick} tick size.`);
    if (orderType === "LIMIT" && offTick(ticketEntryRef)) {
      tickWarnings.push(`Limit price is not aligned to the ${ticketTick} tick size.`);
    }
  }
  const ticketMaxLoss =
    ticketEntryRef !== null && ticketSl !== null && ticketQty !== null
      ? Math.abs(ticketEntryRef - ticketSl) * ticketQty
      : null;
  const ticketMaxGain =
    ticketEntryRef !== null && ticketTgt !== null && ticketQty !== null
      ? Math.abs(ticketTgt - ticketEntryRef) * ticketQty
      : null;
  const ticketPremium =
    orderSide === "BUY" && ticketEntryRef !== null && ticketQty !== null
      ? ticketEntryRef * ticketQty
      : null;
  const suggestedSl =
    ticketLtp !== null
      ? orderSide === "BUY"
        ? Math.max(0.05, ticketLtp - Math.max(2, ticketLtp * 0.08))
        : ticketLtp + Math.max(2, ticketLtp * 0.08)
      : null;
  const suggestedTgt =
    ticketLtp !== null
      ? orderSide === "BUY"
        ? ticketLtp + Math.max(5, ticketLtp * 0.2)
        : Math.max(0.05, ticketLtp - Math.max(5, ticketLtp * 0.2))
      : null;

  const ticketFingerprint = [
    symbol.trim().toUpperCase(),
    orderSide,
    orderType,
    ticketLots ?? "",
    orderType === "LIMIT" ? limitPrice : "",
    holdingMode,
    stopLoss.trim(),
    target.trim(),
    trailingSlPct.trim(),
  ].join("|");
  const ticketLocked = uncertainTicket !== null && uncertainTicket === ticketFingerprint;

  async function submitOrder(e: React.FormEvent) {
    e.preventDefault();
    if (busy || ticketErrors.length > 0 || ticketLocked) return;
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiRequest<{ status: string; trading_symbol: string }>("/paper/orders", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: symbol.trim().toUpperCase(),
          side: orderSide,
          order_type: orderType,
          lots: ticketLots,
          limit_price: orderType === "LIMIT" ? limitPrice : null,
          holding_mode: holdingMode,
          stop_loss_price: stopLoss.trim() ? stopLoss : null,
          target_price: target.trim() ? target : null,
          trailing_sl_pct: trailingSlPct.trim() ? trailingSlPct : null,
          // Stable per ticket so a retry after a lost response cannot
          // duplicate the paper order once the backend honours the key
          // (M12); the resubmit lock below covers the interim.
          idempotency_key: `ui-paper-${ticketFingerprint}`,
        }),
      });
      setUncertainTicket(null);
      setNoticeTone("success");
      setNotice(
        `Paper ${orderSide} order ${res.status} (${holdingMode}, ${ticketLots} lot(s)) for ${res.trading_symbol}. No real order was placed.`
      );
      await refresh();
    } catch (err) {
      if (isOutcomeUnknownError(err)) {
        const outcome = describeActionFailure(err, {
          actionLabel: "Paper order",
          symbol: symbol.trim().toUpperCase(),
          verifyHint:
            "check the paper orders/positions below (refreshed) — resubmitting the identical ticket is locked until you confirm you checked, so the shadow ledger cannot be double-counted.",
          fallback: "Paper order blocked",
        });
        setUncertainTicket(ticketFingerprint);
        setNoticeTone(outcome.tone);
        setNotice(outcome.message);
        await refresh();
      } else {
        setNoticeTone("error");
        setNotice(
          `Paper order NOT placed — the server refused it: ${err instanceof Error ? err.message : "Paper order blocked"}`
        );
      }
    } finally {
      setBusy(false);
    }
  }

  async function exitBasket(basketId: string, label: string) {
    if (rowBusyId) return;
    setRowBusyId(basketId);
    try {
      await apiRequest(`/paper/baskets/${basketId}/exit`, { method: "POST" });
      setPosConfirm(null);
      setNoticeTone("success");
      setNotice(`Paper basket exited for ${label}. No real order was placed.`);
      await refresh();
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Failed to exit basket");
    } finally {
      setRowBusyId(null);
    }
  }

  async function runMonitorNow() {
    if (busy) return;
    setBusy(true);
    try {
      const res = await apiRequest<{ closed_count: number }>("/paper/monitor", { method: "POST" });
      setNoticeTone("success");
      setNotice(`MTM / Trailing-SL check complete (${res.closed_count} position(s) closed).`);
      await refresh();
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Monitor check failed");
    } finally {
      setBusy(false);
    }
  }

  async function exitPos(position: PaperPositionRow) {
    if (rowBusyId) return;
    setRowBusyId(position.id);
    try {
      await apiRequest(`/paper/positions/${position.id}/exit`, { method: "POST" });
      setPosConfirm(null);
      setNoticeTone("success");
      setNotice(`Paper position exited for ${position.trading_symbol}. No real order was placed.`);
      await refresh();
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Failed to exit position");
    } finally {
      setRowBusyId(null);
    }
  }

  async function partialExitPos(position: PaperPositionRow) {
    if (rowBusyId) return;
    setRowBusyId(position.id);
    try {
      const res = await apiRequest<{ exited_quantity: number; net_pnl_inr: string }>(
        `/paper/positions/${position.id}/partial-exit`,
        { method: "POST", body: JSON.stringify({ fraction: "0.50" }) }
      );
      setPosConfirm(null);
      setNoticeTone("success");
      setNotice(
        `Scaled out ${res.exited_quantity} qty of ${position.trading_symbol} (Net ${formatInr(res.net_pnl_inr, 2, { signed: true })}) & trailed runner to breakeven.`
      );
      await refresh();
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Partial scale-out failed");
    } finally {
      setRowBusyId(null);
    }
  }

  async function rollBasketWing(position: PaperPositionRow) {
    if (!position.basket_id || rowBusyId) return;
    setRowBusyId(position.id);
    try {
      const res = await apiRequest<{ rolled_side: string; new_short_strike: string }>(
        `/paper/baskets/${position.basket_id}/roll-wing`,
        { method: "POST", body: JSON.stringify({ shift_steps: 1 }) }
      );
      setPosConfirm(null);
      setNoticeTone("success");
      setNotice(`Rolled untested ${res.rolled_side} wing of ${position.trading_symbol} to strike ${res.new_short_strike}.`);
      await refresh();
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Wing roll failed");
    } finally {
      setRowBusyId(null);
    }
  }

  async function resetAcc() {
    if (busy) return;
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiRequest<{ cash_balance_inr?: string }>("/paper/reset", {
        method: "POST",
      });
      setResetConfirm(false);
      setNoticeTone("success");
      setNotice(
        res.cash_balance_inr
          ? `Paper account reset. Cash balance is now ${formatInr(res.cash_balance_inr)}.`
          : "Paper account reset. Reloading the fresh ledger…"
      );
      await refresh();
    } catch (err) {
      if (isOutcomeUnknownError(err)) {
        setNoticeTone("warning");
        setNotice(
          `Paper reset outcome unknown — the request did not complete (${err instanceof Error ? err.message : "request failed"}). The ledger below has been refreshed; verify the balance before retrying.`
        );
        setResetConfirm(false);
        await refresh();
      } else {
        setNoticeTone("error");
        setNotice(err instanceof Error ? err.message : "Failed to reset account — ledger unchanged");
      }
    } finally {
      setBusy(false);
    }
  }

  async function saveAutoConfig(e: React.FormEvent) {
    e.preventDefault();
    if (autoBusy) return;
    // Validate explicitly — never silently clamp user input (M16).
    const ranges: Array<[string, string, number, number]> = [
      ["Min confidence %", autoMinConf, 50, 99],
      ["Trades per scan", autoMaxPerScan, 1, 5],
      ["Min R:R", autoMinRr, 0.5, 5],
      ["Min liquidity score", autoMinLiq, 0, 95],
      ["Max lots per trade", autoMaxLots, 1, 10],
      ["Max daily auto trades", autoMaxDaily, 1, 30],
      ["Cooldown minutes", autoCooldownMin, 0, 120],
      ["Drawdown pause %", autoDdPausePct, 10, 100],
      ["Trailing SL %", autoTrailPct, 3, 50],
      ["Max correlated positions", autoMaxCorr, 1, 5],
    ];
    const errors: string[] = [];
    const parsed: Record<string, number> = {};
    for (const [label, raw, lo, hi] of ranges) {
      const n = Number(raw);
      if (raw.trim() === "" || !Number.isFinite(n)) {
        errors.push(`${label} must be a number between ${lo} and ${hi}.`);
      } else if (n < lo || n > hi) {
        errors.push(`${label} must be between ${lo} and ${hi} (entered ${raw}).`);
      } else {
        parsed[label] = n;
      }
    }
    setAutoErrors(errors);
    if (errors.length > 0) {
      setNoticeTone("error");
      setNotice("Auto-trade settings were NOT saved — fix the highlighted ranges below.");
      return;
    }
    setNotice(null);
    setAutoBusy(true);
    try {
      const parsedWatchlist = parseWatchlistText(autoWatchlistText);
      const res = await apiRequest<AutoTradeStatus>("/paper/auto-trade/config", {
        method: "PUT",
        body: JSON.stringify({
          enabled: autoEnabled,
          min_confidence: parsed["Min confidence %"],
          allow_ai_signals: autoAi,
          allow_strategy_signals: autoStrat,
          holding_mode: autoHolding,
          max_trades_per_scan: parsed["Trades per scan"],
          require_ai_alignment: autoRequireAiAlign,
          paper_research_mode: autoPaperResearch,
          min_reward_to_risk: parsed["Min R:R"],
          min_liquidity_score: parsed["Min liquidity score"],
          lot_sizing_mode: autoLotMode,
          max_lots_per_trade: parsed["Max lots per trade"],
          max_daily_auto_trades: parsed["Max daily auto trades"],
          cooldown_minutes: parsed["Cooldown minutes"],
          drawdown_pause_pct: parsed["Drawdown pause %"],
          trailing_sl_pct: parsed["Trailing SL %"],
          auto_exit_on_time_stop: autoTimeStop,
          auto_exit_on_ai_reversal: autoAiReversal,
          avoid_opening_closing_window: autoSessionGuard,
          partial_scale_out_enabled: autoPartialScaleOut,
          auto_roll_untested_wings: autoRollWings,
          avoid_midday_chop_ist: autoMiddayChop,
          enable_vix_kelly_sizing: autoVixKelly,
          max_correlated_positions: parsed["Max correlated positions"],
          scan_watchlist: parsedWatchlist.length > 0 ? parsedWatchlist : undefined,
        }),
      });
      setAutoStatus(res);
      syncAutoForm(res.config);
      setNoticeTone("success");
      setNotice(
        res.config.enabled
          ? `Paper Auto-Trade enabled (>${res.config.min_confidence}% · ${res.config.lot_sizing_mode} · R:R >= ${res.config.min_reward_to_risk}).`
          : "Paper Auto-Trade paused."
      );
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Failed to update auto-trade config");
    } finally {
      setAutoBusy(false);
    }
  }

  async function runAutoTradeNow() {
    setNotice(null);
    setAutoBusy(true);
    try {
      const res = await apiRequest<
        AutoTradeStatus & {
          market_closed_warning?: string;
          scan_summary?: {
            auto_traded_count?: number;
            scanned_instruments?: string[];
            skipped_reason?: string | null;
          };
        }
      >("/paper/auto-trade/run", {
        method: "POST",
        body: JSON.stringify({ force: true }),
      });
      setAutoStatus(res);
      if (res.market_closed_warning) {
        setNoticeTone("warning");
        setNotice(res.market_closed_warning);
      } else if (res.scan_summary?.skipped_reason === "SCAN_ALREADY_IN_PROGRESS") {
        setNoticeTone("warning");
        setNotice(
          "Background scan already in progress — waiting for it to finish. Refreshing to show latest evaluations once committed."
        );
        window.setTimeout(() => {
          void refresh(false);
        }, 8000);
      } else {
        const count = res.scan_summary?.auto_traded_count ?? 0;
        setNoticeTone("success");
        setNotice(
          `Auto-trade scan complete (${count} new paper trade(s) placed${res.last_summary ? ` · ${res.last_summary}` : ""
          }).`
        );
      }
      await refresh();
    } catch (err) {
      if (isOutcomeUnknownError(err)) {
        setNoticeTone("warning");
        setNotice(
          "Auto-trade scan exceeded client wait window — refreshing evaluations below to show latest scan progress."
        );
        await refresh();
      } else {
        setNoticeTone("error");
        setNotice(err instanceof Error ? err.message : "Auto-trade scan failed");
      }
    } finally {
      setAutoBusy(false);
    }
  }

  async function toggleAfterHoursOverride(nextOverride: boolean) {
    setNotice(null);
    setAutoBusy(true);
    try {
      await apiRequest<MarketSessionStatus>("/system/market-controls", {
        method: "PUT",
        body: JSON.stringify({ after_hours_testing_override: nextOverride }),
      });
      setNoticeTone("success");
      setNotice(
        nextOverride
          ? "After-Hours Testing Override enabled — simulated PAPER scanner & streaming resumed."
          : "Strict NSE Market-Closed Stop-All restored."
      );
      await refresh();
    } catch (err) {
      setNoticeTone("error");
      setNotice(err instanceof Error ? err.message : "Failed to update after-hours override");
    } finally {
      setAutoBusy(false);
    }
  }

  const openMtmSum = positions
    .filter((p) => p.status === "OPEN")
    .reduce((acc, p) => acc + (Number(p.unrealized_pnl_inr) || 0), 0);
  const displayUnrealizedPnl = account?.unrealized_pnl_inr ?? openMtmSum.toFixed(2);
  const displayNetPnl =
    account?.net_pnl_inr ??
    ((Number(account?.realized_pnl_inr) || 0) + (Number(displayUnrealizedPnl) || 0)).toFixed(2);

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Paper Trading Engine"
          subtitle={
            account
              ? `Isolated ${formatInr(account.initial_capital_inr, 0)} simulated ledger with slippage, statutory Indian charges, and live risk enforcement`
              : "Isolated simulated ledger with slippage, statutory Indian charges, and live risk enforcement"
          }
          badge={<ProvenanceBadge label="PAPER" />}
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <StaleChip updatedAt={lastSyncedMs} staleAfterMs={30000} warnAfterMs={15000} />
              <Button variant="outline" className="font-medium" onClick={runMonitorNow} disabled={busy}>
                <Activity className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Sync MTM &amp; Trailing SL</span>
              </Button>
              <Button variant="outline" disabled={busy} onClick={() => setResetConfirm(true)}>
                <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Reset Account</span>
              </Button>
            </div>
          }
        />

        {authRequired && (
          <div className="rounded-lg border border-info-border bg-info-bg px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs">
            <div className="text-info font-medium">
              Sign in required to load Paper Trading positions, orders, and Auto-Trade controls.
            </div>
            <Link
              href="/login?next=/paper-trading"
              className="px-3 py-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover text-white font-semibold transition-colors shadow-panel"
            >
              Sign In to Paper Trading
            </Link>
          </div>
        )}
        {syncError && (
          <PanelError
            message={`Paper ledger sync failed — figures below may be stale. ${syncError}`}
            onRetry={() => void refresh()}
          />
        )}
        {notice && !authRequired && <NoticeBanner message={notice} tone={noticeTone} />}
        {(killSwitch.active || autoStatus?.diagnostics?.kill_switch_active) && (
          <NoticeBanner
            tone="error"
            message="Kill switch is ACTIVE — the risk engine blocks all new entries, including manual paper tickets. No scan or manual ticket will place trades until it is deactivated."
            action={{ label: "Open Risk Center", href: "/risk" }}
          />
        )}

        {account && (
          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-2.5 text-xs font-mono tabular-nums">
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">CASH BALANCE</div>
              <div className="text-terminal-text font-semibold mt-0.5">
                {formatInr(account.cash_balance_inr)}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">AVAILABLE</div>
              <div className="text-profit font-semibold mt-0.5">
                {formatInr(account.available_funds_inr)}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">RESERVED MARGIN</div>
              <div className="text-warn font-semibold mt-0.5">
                {formatInr(account.reserved_margin_inr)}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">UNREALIZED MTM</div>
              <div className="font-semibold mt-0.5">
                <SignedPnl value={displayUnrealizedPnl} />
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">REALIZED P&amp;L</div>
              <div className="font-semibold mt-0.5">
                <SignedPnl value={account.realized_pnl_inr} />
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">NET P&amp;L</div>
              <div className="font-semibold mt-0.5">
                <SignedPnl value={displayNetPnl} />
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-data text-terminal-muted">TOTAL CHARGES</div>
              <div className="text-terminal-secondary font-semibold mt-0.5">
                {formatInr(account.total_charges_inr)}
              </div>
            </div>
          </div>
        )}

        <form
          onSubmit={submitOrder}
          className="terminal-card p-4 space-y-3 text-xs"
          aria-label="Paper order ticket"
          noValidate
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-terminal-text">Paper Order Ticket</h2>
            <StatusPill tone="paper">PAPER — no real order</StatusPill>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-6 gap-3 items-end font-mono">
            <label className="space-y-1 sm:col-span-2">
              <span className="text-terminal-muted font-medium block font-sans">Option / Equity / Future</span>
              <input
                type="text"
                value={symbol}
                onChange={(e) => setSymbol(e.target.value.toUpperCase())}
                list="paper-symbol-suggestions"
                aria-label="Trading symbol"
                placeholder="e.g. NIFTY26DEC24500CE"
                className="terminal-input w-full min-h-[40px]"
              />
              <datalist id="paper-symbol-suggestions">
                {Array.from(
                  new Set([
                    ...watchlistSymbols,
                    ...positions.map((x) => x.trading_symbol),
                    ...CORE_DEFAULT_WATCHLIST,
                    ...NIFTY_50_STOCKS,
                  ])
                ).map((sym) => (
                  <option key={sym} value={sym} />
                ))}
              </datalist>
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Side</span>
              <select
                aria-label="Order side"
                value={orderSide}
                onChange={(e) => setOrderSide(e.target.value as "BUY" | "SELL")}
                className="terminal-input w-full min-h-[40px]"
              >
                <option value="BUY">BUY</option>
                <option value="SELL">SELL</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Type</span>
              <select
                aria-label="Order type"
                value={orderType}
                onChange={(e) => setOrderType(e.target.value as "MARKET" | "LIMIT")}
                className="terminal-input w-full min-h-[40px]"
              >
                <option value="MARKET">MARKET</option>
                <option value="LIMIT">LIMIT</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Lots (1–20)</span>
              <input
                type="number"
                min={1}
                max={20}
                step={1}
                aria-label="Lots"
                value={lots}
                onChange={(e) => setLots(e.target.value)}
                className="terminal-input w-full min-h-[40px] tabular-nums"
              />
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Holding Style</span>
              <select
                aria-label="Holding mode"
                value={holdingMode}
                onChange={(e) => setHoldingMode(e.target.value as "INTRADAY" | "SWING")}
                className="terminal-input w-full min-h-[40px]"
              >
                <option value="INTRADAY">INTRADAY (MIS)</option>
                <option value="SWING">SWING (NRML 1-5d)</option>
              </select>
            </label>
            {orderType === "LIMIT" && (
              <label className="space-y-1">
                <span className="text-terminal-muted font-medium block font-sans">Limit Price (₹)</span>
                <input
                  type="number"
                  min={0}
                  step="0.05"
                  aria-label="Limit price INR"
                  value={limitPrice}
                  onChange={(e) => setLimitPrice(e.target.value)}
                  className="terminal-input w-full min-h-[40px] tabular-nums"
                />
              </label>
            )}
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Stop-Loss (₹)</span>
              <input
                type="number"
                min={0}
                step="0.05"
                aria-label="Stop-loss INR"
                value={stopLoss}
                onChange={(e) => setStopLoss(e.target.value)}
                className="terminal-input w-full min-h-[40px] tabular-nums"
              />
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Target (₹)</span>
              <input
                type="number"
                min={0}
                step="0.05"
                aria-label="Target INR"
                value={target}
                onChange={(e) => setTarget(e.target.value)}
                className="terminal-input w-full min-h-[40px] tabular-nums"
              />
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted font-medium block font-sans">Trail SL % (0–50)</span>
              <input
                type="number"
                min={0}
                max={50}
                step="0.5"
                aria-label="Trail SL %"
                value={trailingSlPct}
                onChange={(e) => setTrailingSlPct(e.target.value)}
                placeholder="Optional"
                className="terminal-input w-full min-h-[40px] tabular-nums"
              />
            </label>
          </div>

          <div className="flex flex-wrap items-center gap-2 text-data font-mono text-terminal-secondary">
            {ticketLtp !== null ? (
              <span>
                LTP <strong className="text-terminal-text">{formatInr(ticketLtp)}</strong>
                {ticketQuote?.lotSize ? ` · Lot ${ticketQuote.lotSize}` : " · Lot size unavailable"}
                {ticketTick ? ` · Tick ${ticketTick}` : ""}
                {ticketQuote ? ` · as of ${formatTsIst(new Date(ticketQuote.atMs).toISOString())}` : ""}
              </span>
            ) : (
              <span className="text-warn font-semibold">
                LTP unavailable{symbol.trim() ? ` for ${symbol.trim()}` : ""} — enter a valid symbol to verify SL/target ordering.
              </span>
            )}
            {suggestedSl !== null && suggestedTgt !== null && (
              <Button variant="outline" className="font-sans" onClick={() => {
                  setStopLoss(suggestedSl.toFixed(2));
                  setTarget(suggestedTgt.toFixed(2));
                }}>
                Apply suggestion: SL {formatInr(suggestedSl)} · Target {formatInr(suggestedTgt)}
              </Button>
            )}
          </div>
          {ticketQuoteError && symbol.trim() && (
            <p className="text-data text-terminal-muted">Quote lookup: {ticketQuoteError}</p>
          )}

          {ticketErrors.length > 0 && symbol.trim() && (
            <div role="alert" className="rounded-md border border-loss-border bg-loss-bg px-3 py-2 space-y-0.5">
              {ticketErrors.map((err) => (
                <p key={err} className="text-data font-semibold text-loss">{err}</p>
              ))}
            </div>
          )}
          {tickWarnings.length > 0 && (
            <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 space-y-0.5">
              {tickWarnings.map((w) => (
                <p key={w} className="text-data font-semibold text-warn">{w}</p>
              ))}
            </div>
          )}

          <div className="space-y-1.5">
            <div className="text-data font-medium text-terminal-muted">
              Pre-trade summary
              {ticketQty !== null
                ? ` — ${ticketLots} lot(s) × ${ticketQuote?.lotSize} = ${ticketQty} qty`
                : " — quantity unavailable until lot size resolves"}
            </div>
            <PayoffRiskStrip
              maxLossInr={ticketMaxLoss}
              maxGainInr={ticketMaxGain}
              marginInr={ticketPremium}
            />
            <p className="text-data text-terminal-muted">
              {orderSide === "BUY"
                ? "Margin shown is the estimated premium payable (entry × qty) for a long option/equity buy."
                : "Margin for a SELL is computed by the paper engine's margin model and unavailable pre-trade."}{" "}
              Charges: unavailable pre-trade — statutory charges are applied on fill and accumulate in Total Charges above.
              {ticketMaxLoss === null && " Max loss needs both an entry reference and a stop-loss."}
            </p>
          </div>

          {ticketLocked && (
            <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 space-y-2">
              <p className="text-data font-semibold text-warn">
                The previous submission of this exact ticket had an unknown outcome — it may
                already be in the paper ledger. Check the orders/positions below before
                resubmitting, or change any ticket field.
              </p>
              <Button variant="outline" onClick={() => setUncertainTicket(null)}>
                I checked the ledger — allow resubmit
              </Button>
            </div>
          )}
          <Button
            type="submit"
            variant="primary"
            busy={busy}
            busyLabel="Placing paper order…"
            disabled={!ready || ticketErrors.length > 0 || ticketLocked}
            className="w-full sm:w-auto"
          >
            <Activity className="w-3.5 h-3.5" aria-hidden="true" />
            <span>
              Place Paper {orderSide} · {ticketLots ?? "—"} Lot(s) · {orderType}
            </span>
          </Button>
        </form>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="terminal-card overflow-hidden">
            <div className="px-4 py-2.5 border-b border-terminal-border flex flex-wrap items-center justify-between gap-2 text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
              <span>Paper Positions</span>
              <div role="tablist" aria-label="Position status filter" className="flex rounded border border-terminal-border bg-terminal-bg p-0.5 normal-case">
                {(["open", "closed"] as const).map((tab) => (
                  <Button variant="tab" className={`text-data font-mono transition `} key={tab} role="tab" aria-selected={posTab === tab} onClick={() => setPosTab(tab)}>
                    {tab === "open"
                      ? `Open (${positions.filter((x) => x.status === "OPEN").length})`
                      : `Closed (${positions.filter((x) => x.status !== "OPEN").length})`}
                  </Button>
                ))}
              </div>
            </div>
            {!ready && !authRequired ? (
              <div className="p-4">
                <SkeletonRows rows={3} />
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table caption="Paper positions with stop-loss and target distances, P&L, timestamps and exit actions" className="" mobileCards>
                  
                  <TableHead>
                    <Tr>
                      <Th scope="col" className="sticky left-0 z-10 bg-terminal-surface">Symbol</Th>
                      <Th scope="col" className="">Side / Qty</Th>
                      <Th scope="col" className="">Entry / LTP</Th>
                      <Th scope="col" className="">SL (dist.)</Th>
                      <Th scope="col" className="">Target (dist.)</Th>
                      <Th scope="col" className="">P&amp;L</Th>
                      <Th scope="col" className="">Status / Time</Th>
                      <Th scope="col" className="">Action</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {positions.filter((x) => (posTab === "open" ? x.status === "OPEN" : x.status !== "OPEN")).length === 0 ? (
                      <Tr>
                        <Td colSpan={8} className="text-center text-terminal-muted font-sans">
                          {posTab === "open"
                            ? "No paper positions open. Place a simulated trade with the ticket above."
                            : "No closed paper positions yet."}
                        </Td>
                      </Tr>
                    ) : (
                      positions
                        .filter((x) => (posTab === "open" ? x.status === "OPEN" : x.status !== "OPEN"))
                        .map((p) => {
                          const ltp = numOrNull(p.current_price);
                          const sl = numOrNull(p.stop_loss_price);
                          const tgt = numOrNull(p.target_price);
                          const rowBusy = rowBusyId === p.id || (p.basket_id ? rowBusyId === p.basket_id : false);
                          return (
                            <Tr key={p.id} className="hover:bg-terminal-surface/60 transition-colors">
                              <Th scope="row" className="sticky left-0 z-10 bg-terminal-panel font-semibold text-terminal-text">
                                <div>{p.trading_symbol}</div>
                                {(p.basket_id || p.holding_mode) && (
                                  <div className="text-meta font-normal text-info">
                                    {p.holding_mode || "INTRADAY"}
                                    {p.basket_id ? ` · Basket · ${p.strategy_code || "MULTI_LEG"}` : ""}
                                  </div>
                                )}
                              </Th>
                              <Td label="Side / Qty" className="text-terminal-secondary">
                                {p.side} × {p.quantity}
                              </Td>
                              <Td label="Entry / LTP" className="text-terminal-secondary">
                                <div>{formatInr(p.average_entry_price)}</div>
                                <div className="text-data text-terminal-muted">LTP {formatInr(p.current_price)}</div>
                              </Td>
                              <Td label="SL (dist.)" className="text-terminal-secondary">
                                {sl !== null ? (
                                  <>
                                    {formatInr(sl)}{" "}
                                    <span className="text-terminal-muted">({distancePct(sl, ltp)})</span>
                                  </>
                                ) : (
                                  "Unavailable"
                                )}
                              </Td>
                              <Td label="Target (dist.)" className="text-terminal-secondary">
                                {tgt !== null ? (
                                  <>
                                    {formatInr(tgt)}{" "}
                                    <span className="text-terminal-muted">({distancePct(tgt, ltp)})</span>
                                  </>
                                ) : (
                                  "Unavailable"
                                )}
                              </Td>
                              <Td label="P&L" className="">
                                {p.status === "OPEN" ? (
                                  <SignedPnl value={p.unrealized_pnl_inr} />
                                ) : (
                                  <SignedPnl value={p.realized_pnl_inr ?? "0.00"} />
                                )}
                                <span className="block text-meta text-terminal-muted">
                                  {p.status === "OPEN" ? "unrealized" : "realized"}
                                </span>
                              </Td>
                              <Td label="Status / Time" className="">
                                <div className="flex flex-wrap items-center gap-1">
                                  <StatusPill tone={p.status === "OPEN" ? "info" : "neutral"}>{p.status}</StatusPill>
                                  {p.exit_reason && <StatusPill tone="warn">{p.exit_reason}</StatusPill>}
                                  {p.breakeven_triggered ? (
                                    <StatusPill tone="profit">BE+Chg Locked</StatusPill>
                                  ) : (
                                    p.status === "OPEN" &&
                                    p.stop_loss_price &&
                                    p.initial_stop_loss_price &&
                                    Number(p.stop_loss_price) !== Number(p.initial_stop_loss_price) && (
                                      <StatusPill tone="info">Half-Risk Cut</StatusPill>
                                    )
                                  )}
                                </div>
                                <span className="block text-meta text-terminal-muted mt-1">
                                  {p.status === "OPEN"
                                    ? `Opened ${formatTsIst(p.opened_at)}`
                                    : `Closed ${formatTsIst(p.closed_at)}`}
                                </span>
                              </Td>
                              <Td label="Action" className="">
                                {p.status === "OPEN" && (
                                  <div className="flex flex-wrap gap-1.5">
                                    {!p.basket_id &&
                                      !p.partial_exit_taken &&
                                      p.quantity >= 2 * Math.max(1, p.lot_size ?? 1) && (
                                        <Button
                                          variant="primary"
                                          busy={rowBusy}
                                          busyLabel="Scaling…"
                                          disabled={rowBusyId !== null}
                                          onClick={() => setPosConfirm({ kind: "scale", position: p })}
                                        >
                                          Scale 50%
                                        </Button>
                                      )}
                                    {p.basket_id && (p.adjustment_count ?? 0) < 2 && (
                                      <Button
                                        variant="outline"
                                        busy={rowBusy}
                                        busyLabel="Rolling…"
                                        disabled={rowBusyId !== null}
                                        onClick={() => setPosConfirm({ kind: "roll", position: p })}
                                      >
                                        Roll Wing
                                      </Button>
                                    )}
                                    <Button
                                      variant="danger"
                                      busy={rowBusy}
                                      busyLabel="Exiting…"
                                      disabled={rowBusyId !== null}
                                      onClick={() =>
                                        setPosConfirm({ kind: p.basket_id ? "basket" : "exit", position: p })
                                      }
                                    >
                                      {p.basket_id ? "Exit Basket" : "Exit"}
                                    </Button>
                                  </div>
                                )}
                              </Td>
                            </Tr>
                          );
                        })
                    )}
                  </tbody>
                </Table>
              </div>
            )}
          </div>

          <div className="terminal-card overflow-hidden">
            <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
              Paper Orders
            </div>
            {!ready && !authRequired ? (
              <div className="p-4">
                <SkeletonRows rows={3} />
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table caption="Paper orders with type, fill, price, status and creation time" className="" mobileCards>
                  
                  <TableHead>
                    <Tr>
                      <Th scope="col" className="sticky left-0 z-10 bg-terminal-surface">Symbol</Th>
                      <Th scope="col" className="">Side</Th>
                      <Th scope="col" className="">Type</Th>
                      <Th scope="col" className="">Fill</Th>
                      <Th scope="col" className="">Avg Price</Th>
                      <Th scope="col" className="">Status</Th>
                      <Th scope="col" className="">Time</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {orders.length === 0 ? (
                      <Tr>
                        <Td colSpan={7} className="text-center text-terminal-muted font-sans">
                          No paper orders placed.
                        </Td>
                      </Tr>
                    ) : (
                      orders.map((o) => (
                        <Tr key={o.id} className="hover:bg-terminal-surface/60 transition-colors">
                          <Th scope="row" className="sticky left-0 z-10 bg-terminal-panel font-semibold text-terminal-text">
                            {o.trading_symbol}
                          </Th>
                          <Td label="Side" className="text-terminal-secondary">{o.side}</Td>
                          <Td label="Type" className="text-terminal-secondary">{o.order_type}</Td>
                          <Td label="Fill" className="text-terminal-secondary">
                            {o.filled_quantity}/{o.quantity}
                          </Td>
                          <Td label="Avg Price" className="text-terminal-secondary">
                            {o.average_fill_price ? formatInr(o.average_fill_price) : "—"}
                          </Td>
                          <Td label="Status" className="">
                            <StatusPill tone={orderStatusTone(o.status)}>{o.status}</StatusPill>
                          </Td>
                          <Td label="Time" className="text-terminal-muted">{formatTsIst(o.created_at)}</Td>
                        </Tr>
                      ))
                    )}
                  </tbody>
                </Table>
              </div>
            )}
          </div>
        </div>

        {autoStatus && (
          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <Bot className="w-4 h-4 text-info" aria-hidden="true" />
                <span className="font-semibold text-sm text-terminal-text">
                  Autonomous Paper Signal Engine
                </span>
                <span
                  className={`px-2 py-0.5 rounded border text-meta font-mono font-semibold ${!autoStatus.paper_mode_active
                    ? "bg-warn-bg border-warn-border text-warn"
                    : autoStatus.config.enabled
                      ? "bg-profit-bg border-profit-border text-profit"
                      : "bg-terminal-surface border-terminal-border-strong text-terminal-secondary"
                    }`}
                >
                  {!autoStatus.paper_mode_active
                    ? `MODE LOCKED (${autoStatus.trading_mode})`
                    : autoStatus.config.enabled
                      ? `ACTIVE (>${autoStatus.config.min_confidence}% · ${autoStatus.config.lot_sizing_mode})`
                      : "PAUSED"}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {!autoStatus.paper_mode_active && (
                  <Link
                    href="/settings"
                    className="text-data font-semibold text-info hover:underline"
                  >
                    Switch to PAPER Mode →
                  </Link>
                )}
                <Button variant="outline" className="font-medium" aria-expanded={autoExpanded} onClick={() => setAutoExpanded((v) => !v)}>
                  <span>{autoExpanded ? "Collapse" : "Expand"}</span>
                  {autoExpanded ? (
                    <ChevronUp className="w-3.5 h-3.5" aria-hidden="true" />
                  ) : (
                    <ChevronDown className="w-3.5 h-3.5" aria-hidden="true" />
                  )}
                </Button>
                <Button variant="outline" className="font-medium" onClick={() => setShowAdvancedAuto((v) => !v)}>
                  <ShieldCheck className="w-3.5 h-3.5 text-info" aria-hidden="true" />
                  <span>Guardrails</span>
                  {showAdvancedAuto ? (
                    <ChevronUp className="w-3.5 h-3.5" aria-hidden="true" />
                  ) : (
                    <ChevronDown className="w-3.5 h-3.5" aria-hidden="true" />
                  )}
                </Button>
                <Button variant="success" onClick={() => void runAutoTradeNow()} disabled={autoBusy || Boolean(autoStatus.scan_in_progress) || !autoStatus.paper_mode_active || killSwitch.active || Boolean(autoStatus.diagnostics?.kill_switch_active)}>
                  <Play className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>
                    {autoBusy
                      ? "Scanning Signals..."
                      : autoStatus.scan_in_progress
                        ? "Background Scan Running..."
                        : "Scan & Auto-Trade Now"}
                  </span>
                </Button>
              </div>
            </div>

            {autoExpanded && (
              <>
            {autoStatus.market_session && !autoStatus.market_session.workers_active && (
              <div className="rounded-md border border-loss-border bg-loss-bg px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-data">
                <div className="space-y-0.5">
                  <div className="font-mono font-semibold text-loss">
                    STOP ALL · MARKET CLOSED ({autoStatus.market_session.state})
                  </div>
                  <div className="text-loss">
                    {autoStatus.market_session.reason}. Auto-scanner, auto-trader, position monitors, SmartWebSocketV2 &amp; Celery polling are paused until {autoStatus.market_session.next_open_ist}.
                  </div>
                </div>
                <Button variant="danger-outline" className="font-mono" disabled={autoBusy || autoStatus.live_execution_enabled} onClick={() => void toggleAfterHoursOverride(true)}>
                  Enable After-Hours Override
                </Button>
              </div>
            )}

            {autoStatus.market_session && !autoStatus.market_session.is_open && autoStatus.market_session.after_hours_override && (
              <div className="rounded-md border border-info-border bg-info-bg px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-data">
                <div className="font-mono text-info">
                  AFTER-HOURS TESTING OVERRIDE ACTIVE · Market is {autoStatus.market_session.state}, simulated PAPER loops unlocked.
                </div>
                <Button variant="outline" className="font-mono" disabled={autoBusy} onClick={() => void toggleAfterHoursOverride(false)}>
                  Restore Stop-All
                </Button>
              </div>
            )}

            {autoStatus.diagnostics && (
              <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 rounded-md border border-terminal-border bg-terminal-bg/60 px-3 py-2 text-data font-mono tabular-nums">
                <div>
                  <span className="text-terminal-muted block font-sans text-meta">Open Slots</span>
                  <span
                    className={`font-semibold ${autoStatus.diagnostics.open_positions >= autoStatus.diagnostics.max_positions
                      ? "text-warn"
                      : "text-profit"
                      }`}
                  >
                    {autoStatus.diagnostics.open_positions}/{autoStatus.diagnostics.max_positions}
                  </span>
                  {autoStatus.diagnostics.open_positions >= autoStatus.diagnostics.max_positions && (
                    <Link href="/risk" className="ml-1.5 text-meta font-sans text-info hover:underline">
                      Raise
                    </Link>
                  )}
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-meta">Daily Auto Trades</span>
                  <span className="font-semibold text-terminal-text">
                    {autoStatus.diagnostics.daily_auto_trades}/{autoStatus.diagnostics.max_daily_auto_trades}
                  </span>
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-meta">Risk Budget / Trade</span>
                  <span className="font-semibold text-terminal-text">
                    {formatInr(autoStatus.diagnostics.risk_budget_per_trade_inr)}
                  </span>
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-meta">Drawdown Pause</span>
                  <span
                    className={`font-semibold ${autoStatus.diagnostics.drawdown_used_pct >= autoStatus.diagnostics.drawdown_pause_pct
                      ? "text-loss"
                      : "text-terminal-text"
                      }`}
                  >
                    {autoStatus.diagnostics.drawdown_used_pct.toFixed(1)}% /{" "}
                    {autoStatus.diagnostics.drawdown_pause_pct.toFixed(0)}%
                  </span>
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-meta">Cooldowns</span>
                  <span className="font-semibold text-terminal-secondary truncate block">
                    {Object.keys(autoStatus.diagnostics.active_cooldowns).length > 0
                      ? Object.entries(autoStatus.diagnostics.active_cooldowns)
                        .map(([sym, mins]) => `${sym} (${mins}m)`)
                        .join(", ")
                      : "None"}
                  </span>
                </div>
              </div>
            )}

            <form
              onSubmit={saveAutoConfig}
              className="space-y-3 pt-2 border-t border-terminal-border"
            >
              <div className="grid grid-cols-1 sm:grid-cols-6 gap-2.5 items-end">
                <label className="sm:col-span-2 flex items-center gap-2 text-terminal-secondary font-medium py-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoEnabled}
                    onChange={(e) => setAutoEnabled(e.target.checked)}
                  />
                  <span>Auto-Trade Qualified CANDIDATE Signals</span>
                </label>
                <label className="space-y-1 font-mono">
                  <span className="text-data text-terminal-muted block font-sans">
                    Min Confidence (%)
                  </span>
                  <input
                    type="number"
                    min={50}
                    max={99}
                    step="1"
                    value={autoMinConf}
                    onChange={(e) => setAutoMinConf(e.target.value)}
                    className="terminal-input w-full tabular-nums"
                  />
                </label>
                <label className="space-y-1 font-mono">
                  <span className="text-data text-terminal-muted block font-sans">
                    Holding Style
                  </span>
                  <select
                    aria-label="Auto-trade holding style"
                    value={autoHolding}
                    onChange={(e) => setAutoHolding(e.target.value as "INTRADAY" | "SWING")}
                    className="terminal-input w-full"
                  >
                    <option value="INTRADAY">INTRADAY</option>
                    <option value="SWING">SWING</option>
                  </select>
                </label>
                <div className="flex flex-col gap-1 text-data text-terminal-secondary py-1">
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={autoAi}
                      onChange={(e) => setAutoAi(e.target.checked)}
                    />
                    <span>AI Agents</span>
                  </label>
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={autoStrat}
                      onChange={(e) => setAutoStrat(e.target.checked)}
                    />
                    <span>Strategy Engine</span>
                  </label>
                </div>
                <Button variant="outline" type="submit" disabled={autoBusy}>
                  <Save className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Save Auto Settings</span>
                </Button>
              </div>

              {autoErrors.length > 0 && (
                <div role="alert" className="rounded-md border border-loss-border bg-loss-bg px-3 py-2 space-y-0.5">
                  {autoErrors.map((err) => (
                    <p key={err} className="text-data font-semibold text-loss">{err}</p>
                  ))}
                  <p className="text-data text-loss">Values are kept exactly as typed — correct them and save again.</p>
                </div>
              )}

              {showAdvancedAuto && (
                <div className="rounded-md border border-terminal-border bg-terminal-bg/50 p-3 space-y-2.5">
                  <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2.5">
                    <label className="space-y-1 sm:col-span-2">
                      <span className="text-data text-terminal-muted block">Lot Sizing Mode</span>
                      <select
                        aria-label="Lot sizing mode"
                        value={autoLotMode}
                        onChange={(e) => setAutoLotMode(e.target.value as LotSizingMode)}
                        className="terminal-input w-full font-mono"
                      >
                        <option value="CONFIDENCE_SCALED">CONFIDENCE_SCALED</option>
                        <option value="RISK_BUDGET">RISK_BUDGET</option>
                        <option value="FIXED_1_LOT">FIXED_1_LOT</option>
                      </select>
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Max Lots</span>
                      <input
                        type="number"
                        min={1}
                        max={10}
                        value={autoMaxLots}
                        onChange={(e) => setAutoMaxLots(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Trades/Scan</span>
                      <input
                        type="number"
                        min={1}
                        max={5}
                        value={autoMaxPerScan}
                        onChange={(e) => setAutoMaxPerScan(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Min R:R</span>
                      <input
                        type="number"
                        min={0.5}
                        max={5}
                        step="0.1"
                        value={autoMinRr}
                        onChange={(e) => setAutoMinRr(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Min Liquidity</span>
                      <input
                        type="number"
                        min={0}
                        max={95}
                        value={autoMinLiq}
                        onChange={(e) => setAutoMinLiq(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Trail SL %</span>
                      <input
                        type="number"
                        min={3}
                        max={50}
                        step="0.5"
                        value={autoTrailPct}
                        onChange={(e) => setAutoTrailPct(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Cooldown (m)</span>
                      <input
                        type="number"
                        min={0}
                        max={120}
                        value={autoCooldownMin}
                        onChange={(e) => setAutoCooldownMin(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                  </div>

                  <div className="grid grid-cols-1 sm:grid-cols-4 lg:grid-cols-6 gap-2.5 items-end">
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">Daily Cap</span>
                      <input
                        type="number"
                        min={1}
                        max={30}
                        value={autoMaxDaily}
                        onChange={(e) => setAutoMaxDaily(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <label className="space-y-1 font-mono">
                      <span className="text-data text-terminal-muted block font-sans">DD Pause %</span>
                      <input
                        type="number"
                        min={10}
                        max={100}
                        value={autoDdPausePct}
                        onChange={(e) => setAutoDdPausePct(e.target.value)}
                        className="terminal-input w-full tabular-nums"
                      />
                    </label>
                    <div className="sm:col-span-2 lg:col-span-4 space-y-1 font-mono">
                      <div className="flex flex-wrap items-center justify-between gap-1.5 font-sans">
                        <span className="text-data text-terminal-muted">
                          Auto-Scan Watchlist ({parseWatchlistText(autoWatchlistText).length}/75 F&amp;O / EQ underlyings)
                        </span>
                        <div className="flex flex-wrap items-center gap-1">
                          <Button variant="outline" className="text-meta" onClick={() => setAutoWatchlistText(NIFTY_50_STOCKS.join(", "))}>
                            Nifty 50 (50)
                          </Button>
                          <Button variant="outline" className="text-meta" onClick={() =>
                              setAutoWatchlistText(
                                Array.from(new Set(["NIFTY", "BANKNIFTY", "FINNIFTY", ...NIFTY_50_STOCKS])).join(", ")
                              )
                            }>
                            Indices + Nifty 50 (53)
                          </Button>
                          <Button variant="outline" className="text-meta" onClick={() => setAutoWatchlistText(CORE_DEFAULT_WATCHLIST.join(", "))}>
                            Core 8
                          </Button>
                        </div>
                      </div>
                      <textarea
                        rows={3}
                        aria-label="Auto-Scan Watchlist"
                        value={autoWatchlistText}
                        onChange={(e) => setAutoWatchlistText(e.target.value)}
                        className="terminal-input w-full uppercase text-data leading-relaxed"
                      />
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-4 pt-1 text-data text-terminal-secondary">
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoRequireAiAlign}
                        onChange={(e) => setAutoRequireAiAlign(e.target.checked)}
                      />
                      <span>Require AI Alignment / Veto</span>
                    </label>
                    <label
                      className="inline-flex items-center gap-1.5 cursor-pointer text-warn dark:text-warn"
                      title="PAPER-only opt-in: evaluates directional WAIT setups blocked only by risk-neutral EV vetoes using trend_conditional_drift EV > 0. Capped at 1 lot, excluded from live shadow proof, and hard-blocked in LIVE mode."
                    >
                      <input
                        type="checkbox"
                        checked={autoPaperResearch}
                        onChange={(e) => setAutoPaperResearch(e.target.checked)}
                      />
                      <span>Paper Research Mode (PAPER-only · drift EV, max 1 lot)</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoTimeStop}
                        onChange={(e) => setAutoTimeStop(e.target.checked)}
                      />
                      <span>Auto-Exit Intraday Time-Stop</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoAiReversal}
                        onChange={(e) => setAutoAiReversal(e.target.checked)}
                      />
                      <span>Auto-Exit on AI Reversal</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoSessionGuard}
                        onChange={(e) => setAutoSessionGuard(e.target.checked)}
                      />
                      <span>Avoid Open/Close Spike Window</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoPartialScaleOut}
                        onChange={(e) => setAutoPartialScaleOut(e.target.checked)}
                      />
                      <span>50% Scale-Out @ +1R</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoRollWings}
                        onChange={(e) => setAutoRollWings(e.target.checked)}
                      />
                      <span>Auto-Roll Untested Wing</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoMiddayChop}
                        onChange={(e) => setAutoMiddayChop(e.target.checked)}
                      />
                      <span>Skip Midday Chop (11:45-13:15)</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoVixKelly}
                        onChange={(e) => setAutoVixKelly(e.target.checked)}
                      />
                      <span>VIX &amp; Quarter-Kelly Sizing</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 font-mono">
                      <span>Max Correlated:</span>
                      <input
                        type="number"
                        min={1}
                        max={5}
                        value={autoMaxCorr}
                        onChange={(e) => setAutoMaxCorr(e.target.value)}
                        className="terminal-input w-12 py-0.5 text-center"
                      />
                    </label>
                    <span className="text-data text-terminal-muted">
                      After-hours override is controlled from the market-closed banner above (single control).
                    </span>
                  </div>
                </div>
              )}
            </form>

            {autoStatus.recent_actions.length > 0 && (
              <div className="border-t border-terminal-border pt-2.5 space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2 text-data font-mono text-terminal-muted">
                  <span>RECENT AUTO-TRADE EVALUATIONS</span>
                  {autoStatus.last_summary && <span>{autoStatus.last_summary}</span>}
                </div>
                <div className="overflow-x-auto rounded border border-terminal-border">
                  <Table caption="Recent auto-trade evaluations with time, symbol and outcome" className="text-data">
                    <TableHead>
                      <Tr>
                        <Th className="">Time IST</Th>
                        <Th className="">Setup</Th>
                        <Th className="">Source</Th>
                        <Th className="">Conf / Score</Th>
                        <Th className="">Outcome</Th>
                        <Th className="">Detail</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {autoStatus.recent_actions.slice(0, 10).map((act, idx) => (
                        <Tr key={`${act.ts_utc}-${act.instrument}-${idx}`}>
                          <Td className="text-terminal-muted whitespace-nowrap">
                            {act.ts_ist.slice(11, 19)}
                          </Td>
                          <Td className="font-semibold text-terminal-text">
                            {act.instrument} · {act.strategy_code}
                          </Td>
                          <Td className="text-terminal-secondary">{act.source}</Td>
                          <Td className="font-semibold text-info">
                            {act.score_pct > 0 ? `${act.score_pct.toFixed(1)}%` : "-"}
                          </Td>
                          <Td className="">
                            <span
                              className={`px-1.5 py-0.5 rounded border text-meta font-semibold ${OUTCOME_BADGE_STYLES[act.status] ||
                                "bg-warn-bg border-warn-border text-warn"
                                }`}
                            >
                              {act.status}
                            </span>
                          </Td>
                          <Td className="font-sans text-terminal-secondary">
                            {act.reason}
                          </Td>
                        </Tr>
                      ))}
                    </tbody>
                  </Table>
                </div>
              </div>
            )}
              </>
            )}
          </div>
        )}

        <ConfirmAction
          open={resetConfirm}
          tone="danger"
          title="Reset paper account?"
          confirmLabel="Reset paper account"
          cancelLabel="Keep paper ledger"
          busy={busy}
          requireCheckboxLabel="I understand this permanently erases the paper ledger described above."
          onCancel={() => setResetConfirm(false)}
          onConfirm={() => void resetAcc()}
          body={
            <div className="space-y-3">
              <p>
                Resetting wipes the simulated ledger used as expectancy evidence for scaling
                decisions. This cannot be undone.
              </p>
              <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                <dt className="text-terminal-muted">Open positions erased</dt>
                <dd className="font-semibold text-terminal-text text-right">
                  {positions.filter((x) => x.status === "OPEN").length}
                </dd>
                <dt className="text-terminal-muted">Total positions erased</dt>
                <dd className="text-right">{positions.length}</dd>
                <dt className="text-terminal-muted">Orders erased</dt>
                <dd className="text-right">{orders.length}</dd>
                <dt className="text-terminal-muted">Realized P&amp;L erased</dt>
                <dd className="text-right">
                  {account ? formatInr(account.realized_pnl_inr, 2, { signed: true }) : "Unavailable"}
                </dd>
                <dt className="text-terminal-muted">Charges history erased</dt>
                <dd className="text-right">{account ? formatInr(account.total_charges_inr) : "Unavailable"}</dd>
              </dl>
              <p>Cash, margin and P&amp;L history return to the initial simulated capital.</p>
            </div>
          }
        />

        <ConfirmAction
          open={posConfirm !== null}
          tone="danger"
          title={
            posConfirm?.kind === "scale"
              ? "Scale out 50% of this paper position?"
              : posConfirm?.kind === "roll"
                ? "Roll the untested wing of this paper basket?"
                : posConfirm?.kind === "basket"
                  ? "Exit this entire paper basket?"
                  : "Exit this paper position?"
          }
          confirmLabel={
            posConfirm?.kind === "scale"
              ? "Scale out 50%"
              : posConfirm?.kind === "roll"
                ? "Roll wing"
                : posConfirm?.kind === "basket"
                  ? "Exit basket"
                  : "Exit position"
          }
          cancelLabel="Keep position"
          busy={rowBusyId !== null}
          onCancel={() => setPosConfirm(null)}
          onConfirm={() => {
            if (!posConfirm) return;
            if (posConfirm.kind === "scale") void partialExitPos(posConfirm.position);
            else if (posConfirm.kind === "roll") void rollBasketWing(posConfirm.position);
            else if (posConfirm.kind === "basket" && posConfirm.position.basket_id)
              void exitBasket(posConfirm.position.basket_id, posConfirm.position.trading_symbol);
            else void exitPos(posConfirm.position);
          }}
          body={
            posConfirm ? (
              <div className="space-y-3">
                <p>
                  {posConfirm.kind === "scale"
                    ? "This books roughly half the quantity at current simulated price and trails runner to breakeven."
                    : posConfirm.kind === "roll"
                      ? "This rolls the untested short wing one strike step toward spot, changing basket's risk profile."
                      : posConfirm.kind === "basket"
                        ? "This closes every leg of the basket at current simulated prices."
                        : "This closes the full quantity at current simulated price."}{" "}
                  Paper only — no real order is placed.
                </p>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">{posConfirm.position.trading_symbol}</dd>
                  <dt className="text-terminal-muted">Side / Qty</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {posConfirm.position.side} {posConfirm.position.quantity}
                    {posConfirm.kind === "scale" ? ` (exits ~${Math.floor(posConfirm.position.quantity / 2)})` : ""}
                  </dd>
                  <dt className="text-terminal-muted">Entry</dt>
                  <dd className="text-right">{formatInr(posConfirm.position.average_entry_price)}</dd>
                  <dt className="text-terminal-muted">LTP</dt>
                  <dd className="text-right">{formatInr(posConfirm.position.current_price)}</dd>
                  <dt className="text-terminal-muted">Unrealized P&amp;L</dt>
                  <dd className="text-right">
                    <SignedPnl value={posConfirm.position.unrealized_pnl_inr} />
                  </dd>
                  <dt className="text-terminal-muted">SL / Target</dt>
                  <dd className="text-right">
                    {posConfirm.position.stop_loss_price ? formatInr(posConfirm.position.stop_loss_price) : "—"} /{" "}
                    {posConfirm.position.target_price ? formatInr(posConfirm.position.target_price) : "—"}
                  </dd>
                  {posConfirm.kind === "roll" && (
                    <>
                      <dt className="text-terminal-muted">Adjustments used</dt>
                      <dd className="text-right">{posConfirm.position.adjustment_count ?? 0} / 2</dd>
                    </>
                  )}
                </dl>
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
