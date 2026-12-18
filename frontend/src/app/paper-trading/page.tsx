"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { Activity, Bot, ChevronDown, ChevronUp, Play, RotateCcw, Save, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { ApiError, apiRequest, getStoredAccessToken, subscribeAuthChanges } from "@/lib/api";
import { formatInr } from "@/lib/format";
import type { MarketSessionStatus } from "@/types/trading";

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
  EXECUTED: "bg-emerald-50 border-emerald-200 text-emerald-800",
  TIME_STOP_EXPIRED: "bg-sky-50 border-sky-200 text-sky-800",
  AI_REVERSAL_EXIT: "bg-indigo-50 border-indigo-200 text-indigo-800",
  PARTIAL_SCALE_OUT: "bg-emerald-50 border-emerald-200 text-emerald-800",
  WING_ROLLED: "bg-sky-50 border-sky-200 text-sky-800",
  SKIPPED_CORRELATION_CAP: "bg-amber-50 border-amber-200 text-amber-800",
  SKIPPED_MIDDAY_CHOP: "bg-amber-50 border-amber-200 text-amber-800",
  LIFECYCLE_EXIT: "bg-sky-50 border-sky-200 text-sky-800",
  SKIPPED_AI_VETO: "bg-rose-50 border-rose-200 text-rose-800",
  SKIPPED_BIAS_CONFLICT: "bg-rose-50 border-rose-200 text-rose-800",
  SKIPPED_RISK: "bg-rose-50 border-rose-200 text-rose-800",
  SKIPPED_DRAWDOWN_GUARD: "bg-rose-50 border-rose-200 text-rose-800",
  SKIPPED_KILL_SWITCH: "bg-rose-50 border-rose-200 text-rose-800",
};

export default function PaperTradingPage() {
  const [account, setAccount] = useState<PaperAccount | null>(null);
  const [orders, setOrders] = useState<PaperOrderRow[]>([]);
  const [positions, setPositions] = useState<PaperPositionRow[]>([]);
  const [autoStatus, setAutoStatus] = useState<AutoTradeStatus | null>(null);
  const [autoEnabled, setAutoEnabled] = useState(false);
  const [autoMinConf, setAutoMinConf] = useState("80");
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
  const [autoRequireAiAlign, setAutoRequireAiAlign] = useState(true);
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
  const [holdingMode, setHoldingMode] = useState<"INTRADAY" | "SWING">("INTRADAY");
  const [stopLoss, setStopLoss] = useState("");
  const [target, setTarget] = useState("");
  const [trailingSlPct, setTrailingSlPct] = useState("");
  const [ready, setReady] = useState(false);
  const [authRequired, setAuthRequired] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const [lastSyncedIst, setLastSyncedIst] = useState<string | null>(null);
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
      } else {
        setSyncError(null);
        setLastSyncedIst(
          new Date().toLocaleTimeString("en-IN", {
            timeZone: "Asia/Kolkata",
            hour12: false,
          })
        );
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
              const entry = Number(atm.CE.ask_price || atm.CE.ltp);
              if (entry > 10) {
                const sl = Math.round((entry - 2.0) * 20) / 20;
                const tgt = Math.round((entry + 5.0) * 20) / 20;
                setStopLoss((prev) => prev || sl.toFixed(2));
                setTarget((prev) => prev || tgt.toFixed(2));
              }
            }
          })
          .catch(() => {
            // Optional order-ticket default prefill should never block ledger sync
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
            setLastSyncedIst(
              new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
            );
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
            setLastSyncedIst(
              new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
            );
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
      void refresh(!symbolSeededRef.current, controller.signal);
    }, wsConnected ? 10000 : 5000);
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

  async function submitOrder(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiRequest<{ status: string; trading_symbol: string }>("/paper/orders", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: symbol,
          side: "BUY",
          order_type: "MARKET",
          lots: 1,
          holding_mode: holdingMode,
          stop_loss_price: stopLoss,
          target_price: target,
          trailing_sl_pct: trailingSlPct ? trailingSlPct : null,
        }),
      });
      setNotice(`Paper order ${res.status} (${holdingMode}) for ${res.trading_symbol}.`);
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Paper order blocked");
    } finally {
      setBusy(false);
    }
  }

  async function exitBasket(basketId: string) {
    setBusy(true);
    try {
      await apiRequest(`/paper/baskets/${basketId}/exit`, { method: "POST" });
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to exit basket");
    } finally {
      setBusy(false);
    }
  }

  async function runMonitorNow() {
    setBusy(true);
    try {
      const res = await apiRequest<{ closed_count: number }>("/paper/monitor", { method: "POST" });
      setNotice(`MTM / Trailing-SL check complete (${res.closed_count} position(s) closed).`);
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Monitor check failed");
    } finally {
      setBusy(false);
    }
  }

  async function exitPos(id: string) {
    setBusy(true);
    try {
      await apiRequest(`/paper/positions/${id}/exit`, { method: "POST" });
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to exit position");
    } finally {
      setBusy(false);
    }
  }

  async function partialExitPos(id: string) {
    setBusy(true);
    try {
      const res = await apiRequest<{ exited_quantity: number; net_pnl_inr: string }>(
        `/paper/positions/${id}/partial-exit`,
        { method: "POST", body: JSON.stringify({ fraction: "0.50" }) }
      );
      setNotice(`Scaled out ${res.exited_quantity} qty (Net ₹${res.net_pnl_inr}) & trailed runner to breakeven.`);
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Partial scale-out failed");
    } finally {
      setBusy(false);
    }
  }

  async function rollBasketWing(basketId: string) {
    setBusy(true);
    try {
      const res = await apiRequest<{ rolled_side: string; new_short_strike: string }>(
        `/paper/baskets/${basketId}/roll-wing`,
        { method: "POST", body: JSON.stringify({ shift_steps: 1 }) }
      );
      setNotice(`Rolled untested ${res.rolled_side} wing to strike ${res.new_short_strike}.`);
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Wing roll failed");
    } finally {
      setBusy(false);
    }
  }

  async function resetAcc() {
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiRequest<{ cash_balance_inr?: string }>("/paper/reset", {
        method: "POST",
      });
      setNotice(`Paper account reset to ${formatInr(res.cash_balance_inr ?? 50000)}.`);
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to reset account");
    } finally {
      setBusy(false);
    }
  }

  async function saveAutoConfig(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    setAutoBusy(true);
    try {
      const threshold = Math.max(50, Math.min(99, Number(autoMinConf) || 80));
      const parsedWatchlist = parseWatchlistText(autoWatchlistText);
      const res = await apiRequest<AutoTradeStatus>("/paper/auto-trade/config", {
        method: "PUT",
        body: JSON.stringify({
          enabled: autoEnabled,
          min_confidence: threshold,
          allow_ai_signals: autoAi,
          allow_strategy_signals: autoStrat,
          holding_mode: autoHolding,
          max_trades_per_scan: Math.max(1, Math.min(5, Number(autoMaxPerScan) || 2)),
          require_ai_alignment: autoRequireAiAlign,
          min_reward_to_risk: Math.max(0.5, Math.min(5, Number(autoMinRr) || 1.2)),
          min_liquidity_score: Math.max(0, Math.min(95, Number(autoMinLiq) || 25)),
          lot_sizing_mode: autoLotMode,
          max_lots_per_trade: Math.max(1, Math.min(10, Number(autoMaxLots) || 2)),
          max_daily_auto_trades: Math.max(1, Math.min(30, Number(autoMaxDaily) || 8)),
          cooldown_minutes: Math.max(0, Math.min(120, Number(autoCooldownMin) || 0)),
          drawdown_pause_pct: Math.max(10, Math.min(100, Number(autoDdPausePct) || 60)),
          trailing_sl_pct: Math.max(3, Math.min(50, Number(autoTrailPct) || 15)),
          auto_exit_on_time_stop: autoTimeStop,
          auto_exit_on_ai_reversal: autoAiReversal,
          avoid_opening_closing_window: autoSessionGuard,
          partial_scale_out_enabled: autoPartialScaleOut,
          auto_roll_untested_wings: autoRollWings,
          avoid_midday_chop_ist: autoMiddayChop,
          enable_vix_kelly_sizing: autoVixKelly,
          max_correlated_positions: Math.max(1, Math.min(5, Number(autoMaxCorr) || 1)),
          scan_watchlist: parsedWatchlist.length > 0 ? parsedWatchlist : undefined,
        }),
      });
      setAutoStatus(res);
      syncAutoForm(res.config);
      setNotice(
        res.config.enabled
          ? `Paper Auto-Trade enabled (>${res.config.min_confidence}% · ${res.config.lot_sizing_mode} · R:R >= ${res.config.min_reward_to_risk}).`
          : "Paper Auto-Trade paused."
      );
    } catch (err) {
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
          scan_summary?: { auto_traded_count?: number; scanned_instruments?: string[] };
        }
      >("/paper/auto-trade/run", {
        method: "POST",
        body: JSON.stringify({ force: true }),
      });
      setAutoStatus(res);
      if (res.market_closed_warning) {
        setNotice(res.market_closed_warning);
      } else {
        const count = res.scan_summary?.auto_traded_count ?? 0;
        setNotice(
          `Auto-trade scan complete (${count} new paper trade(s) placed${res.last_summary ? ` · ${res.last_summary}` : ""
          }).`
        );
      }
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Auto-trade scan failed");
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
      setNotice(
        nextOverride
          ? "After-Hours Testing Override enabled — simulated PAPER scanner & streaming resumed."
          : "Strict NSE Market-Closed Stop-All restored."
      );
      await refresh();
    } catch (err) {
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
          subtitle={`Isolated ${formatInr(account?.initial_capital_inr ?? 50000, 0)} simulated ledger with slippage, statutory Indian charges, and live risk enforcement`}
          badge={<ProvenanceBadge label="PAPER" />}
          actions={
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                onClick={runMonitorNow}
                disabled={busy}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-sky-200 bg-sky-50 hover:bg-sky-100 disabled:opacity-50 text-xs font-medium text-sky-800 shadow-panel transition-colors"
              >
                <Activity className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Sync MTM &amp; Trailing SL</span>
              </button>
              <button
                type="button"
                onClick={resetAcc}
                disabled={busy}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface disabled:opacity-50 text-xs font-medium text-terminal-secondary shadow-panel transition-colors"
              >
                <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Reset Account</span>
              </button>
            </div>
          }
        />

        {authRequired && (
          <div className="rounded-lg border border-sky-200 bg-sky-50 px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs">
            <div className="text-sky-900 font-medium">
              Sign in required to load Paper Trading positions, orders, and Auto-Trade controls.
            </div>
            <Link
              href="/login?next=/paper-trading"
              className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-semibold transition-colors shadow-panel"
            >
              Sign In to Paper Trading
            </Link>
          </div>
        )}
        {syncError && <NoticeBanner message={syncError} tone="warning" />}
        {notice && !authRequired && <NoticeBanner message={notice} tone="info" />}

        {account && (
          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-2.5 text-xs font-mono tabular-nums">
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">CASH BALANCE</div>
              <div className="text-terminal-text font-semibold mt-0.5">
                {formatInr(account.cash_balance_inr)}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">AVAILABLE</div>
              <div className="text-emerald-700 font-semibold mt-0.5">
                {formatInr(account.available_funds_inr)}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">RESERVED MARGIN</div>
              <div className="text-amber-700 font-semibold mt-0.5">
                {formatInr(account.reserved_margin_inr)}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">UNREALIZED MTM</div>
              <div className={`font-semibold mt-0.5 ${pnlTone(displayUnrealizedPnl)}`}>
                {formatInr(displayUnrealizedPnl, 2, { signed: true })}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">REALIZED P&amp;L</div>
              <div className={`font-semibold mt-0.5 ${pnlTone(account.realized_pnl_inr)}`}>
                {formatInr(account.realized_pnl_inr, 2, { signed: true })}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">NET P&amp;L</div>
              <div className={`font-semibold mt-0.5 ${pnlTone(displayNetPnl)}`}>
                {formatInr(displayNetPnl, 2, { signed: true })}
              </div>
            </div>
            <div className="terminal-card p-3">
              <div className="text-[11px] text-terminal-muted">TOTAL CHARGES</div>
              <div className="text-terminal-secondary font-semibold mt-0.5">
                {formatInr(account.total_charges_inr)}
              </div>
            </div>
          </div>
        )}

        {autoStatus && (
          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <Bot className="w-4 h-4 text-sky-700" aria-hidden="true" />
                <span className="font-semibold text-sm text-terminal-text">
                  Autonomous Paper Signal Engine
                </span>
                <span
                  className={`px-2 py-0.5 rounded border text-[10px] font-mono font-semibold ${!autoStatus.paper_mode_active
                    ? "bg-amber-50 border-amber-200 text-amber-800"
                    : autoStatus.config.enabled
                      ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                      : "bg-slate-100 border-slate-300 text-slate-700"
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
                    className="text-[11px] font-semibold text-sky-700 hover:underline"
                  >
                    Switch to PAPER Mode →
                  </Link>
                )}
                <button
                  type="button"
                  onClick={() => setShowAdvancedAuto((v) => !v)}
                  className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md border border-terminal-border bg-terminal-bg hover:bg-terminal-surface text-terminal-secondary font-medium transition-colors"
                >
                  <ShieldCheck className="w-3.5 h-3.5 text-sky-700" aria-hidden="true" />
                  <span>Guardrails</span>
                  {showAdvancedAuto ? (
                    <ChevronUp className="w-3.5 h-3.5" aria-hidden="true" />
                  ) : (
                    <ChevronDown className="w-3.5 h-3.5" aria-hidden="true" />
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => void runAutoTradeNow()}
                  disabled={autoBusy || !autoStatus.paper_mode_active}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 disabled:opacity-50 text-white font-semibold shadow-panel transition-colors"
                >
                  <Play className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>{autoBusy ? "Scanning Signals..." : "Scan & Auto-Trade Now"}</span>
                </button>
              </div>
            </div>

            {autoStatus.market_session && !autoStatus.market_session.workers_active && (
              <div className="rounded-md border border-rose-200 bg-rose-50/90 dark:bg-rose-950/40 dark:border-rose-800/60 px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                <div className="space-y-0.5">
                  <div className="font-mono font-semibold text-rose-800 dark:text-rose-300">
                    STOP ALL · MARKET CLOSED ({autoStatus.market_session.state})
                  </div>
                  <div className="text-rose-700 dark:text-rose-300/90">
                    {autoStatus.market_session.reason}. Auto-scanner, auto-trader, position monitors, SmartWebSocketV2 &amp; Celery polling are paused until {autoStatus.market_session.next_open_ist}.
                  </div>
                </div>
                <button
                  type="button"
                  disabled={autoBusy || autoStatus.live_execution_enabled}
                  onClick={() => void toggleAfterHoursOverride(true)}
                  className="px-2.5 py-1 rounded border border-rose-300 bg-white dark:bg-terminal-panel hover:bg-rose-100 text-rose-800 dark:text-rose-200 font-mono font-semibold transition-colors disabled:opacity-50"
                >
                  Enable After-Hours Override
                </button>
              </div>
            )}

            {autoStatus.market_session && !autoStatus.market_session.is_open && autoStatus.market_session.after_hours_override && (
              <div className="rounded-md border border-sky-200 bg-sky-50/90 dark:bg-sky-950/40 dark:border-sky-800/60 px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                <div className="font-mono text-sky-800 dark:text-sky-300">
                  AFTER-HOURS TESTING OVERRIDE ACTIVE · Market is {autoStatus.market_session.state}, simulated PAPER loops unlocked.
                </div>
                <button
                  type="button"
                  disabled={autoBusy}
                  onClick={() => void toggleAfterHoursOverride(false)}
                  className="px-2.5 py-1 rounded border border-sky-300 bg-white dark:bg-terminal-panel hover:bg-sky-100 text-sky-800 dark:text-sky-200 font-mono font-semibold transition-colors disabled:opacity-50"
                >
                  Restore Stop-All
                </button>
              </div>
            )}

            {autoStatus.diagnostics && (
              <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 rounded-md border border-terminal-border bg-terminal-bg/60 px-3 py-2 text-[11px] font-mono tabular-nums">
                <div>
                  <span className="text-terminal-muted block font-sans text-[10px]">Open Slots</span>
                  <span
                    className={`font-semibold ${autoStatus.diagnostics.open_positions >= autoStatus.diagnostics.max_positions
                      ? "text-amber-700"
                      : "text-emerald-700"
                      }`}
                  >
                    {autoStatus.diagnostics.open_positions}/{autoStatus.diagnostics.max_positions}
                  </span>
                  {autoStatus.diagnostics.open_positions >= autoStatus.diagnostics.max_positions && (
                    <Link href="/risk" className="ml-1.5 text-[10px] font-sans text-sky-700 hover:underline">
                      Raise
                    </Link>
                  )}
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-[10px]">Daily Auto Trades</span>
                  <span className="font-semibold text-terminal-text">
                    {autoStatus.diagnostics.daily_auto_trades}/{autoStatus.diagnostics.max_daily_auto_trades}
                  </span>
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-[10px]">Risk Budget / Trade</span>
                  <span className="font-semibold text-terminal-text">
                    {formatInr(autoStatus.diagnostics.risk_budget_per_trade_inr)}
                  </span>
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-[10px]">Drawdown Pause</span>
                  <span
                    className={`font-semibold ${autoStatus.diagnostics.drawdown_used_pct >= autoStatus.diagnostics.drawdown_pause_pct
                      ? "text-rose-700"
                      : "text-terminal-text"
                      }`}
                  >
                    {autoStatus.diagnostics.drawdown_used_pct.toFixed(1)}% /{" "}
                    {autoStatus.diagnostics.drawdown_pause_pct.toFixed(0)}%
                  </span>
                </div>
                <div>
                  <span className="text-terminal-muted block font-sans text-[10px]">Cooldowns</span>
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
                  <span className="text-[11px] text-terminal-muted block font-sans">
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
                  <span className="text-[11px] text-terminal-muted block font-sans">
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
                <div className="flex flex-col gap-1 text-[11px] text-terminal-secondary py-1">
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
                <button
                  type="submit"
                  disabled={autoBusy}
                  className="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface disabled:opacity-50 text-terminal-text font-semibold shadow-panel transition-colors"
                >
                  <Save className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Save Auto Settings</span>
                </button>
              </div>

              {showAdvancedAuto && (
                <div className="rounded-md border border-terminal-border bg-terminal-bg/50 p-3 space-y-2.5">
                  <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2.5">
                    <label className="space-y-1 sm:col-span-2">
                      <span className="text-[11px] text-terminal-muted block">Lot Sizing Mode</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Max Lots</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Trades/Scan</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Min R:R</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Min Liquidity</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Trail SL %</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Cooldown (m)</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">Daily Cap</span>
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
                      <span className="text-[11px] text-terminal-muted block font-sans">DD Pause %</span>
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
                        <span className="text-[11px] text-terminal-muted">
                          Auto-Scan Watchlist ({parseWatchlistText(autoWatchlistText).length}/75 F&amp;O / EQ underlyings)
                        </span>
                        <div className="flex flex-wrap items-center gap-1">
                          <button
                            type="button"
                            onClick={() => setAutoWatchlistText(NIFTY_50_STOCKS.join(", "))}
                            className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-[10px] text-terminal-secondary hover:text-terminal-text transition-colors"
                          >
                            Nifty 50 (50)
                          </button>
                          <button
                            type="button"
                            onClick={() =>
                              setAutoWatchlistText(
                                Array.from(new Set(["NIFTY", "BANKNIFTY", "FINNIFTY", ...NIFTY_50_STOCKS])).join(", ")
                              )
                            }
                            className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-[10px] text-terminal-secondary hover:text-terminal-text transition-colors"
                          >
                            Indices + Nifty 50 (53)
                          </button>
                          <button
                            type="button"
                            onClick={() => setAutoWatchlistText(CORE_DEFAULT_WATCHLIST.join(", "))}
                            className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-[10px] text-terminal-muted hover:text-terminal-text transition-colors"
                          >
                            Core 8
                          </button>
                        </div>
                      </div>
                      <textarea
                        rows={3}
                        aria-label="Auto-Scan Watchlist"
                        value={autoWatchlistText}
                        onChange={(e) => setAutoWatchlistText(e.target.value)}
                        className="terminal-input w-full uppercase text-[11px] leading-relaxed"
                      />
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-4 pt-1 text-[11px] text-terminal-secondary">
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={autoRequireAiAlign}
                        onChange={(e) => setAutoRequireAiAlign(e.target.checked)}
                      />
                      <span>Require AI Alignment / Veto</span>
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
                    <button
                      type="button"
                      disabled={autoBusy || autoStatus.live_execution_enabled}
                      onClick={() =>
                        void toggleAfterHoursOverride(!Boolean(autoStatus.market_session?.after_hours_override))
                      }
                      className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-terminal-secondary font-mono text-[10px] disabled:opacity-50"
                    >
                      {autoStatus.market_session?.after_hours_override
                        ? "After-Hours Override: ON"
                        : "After-Hours Override: OFF"}
                    </button>
                  </div>
                </div>
              )}
            </form>

            {autoStatus.recent_actions.length > 0 && (
              <div className="border-t border-terminal-border pt-2.5 space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-terminal-muted">
                  <span>RECENT AUTO-TRADE EVALUATIONS</span>
                  {autoStatus.last_summary && <span>{autoStatus.last_summary}</span>}
                </div>
                <div className="overflow-x-auto rounded border border-terminal-border">
                  <table className="w-full text-left text-[11px] font-mono tabular-nums">
                    <thead className="terminal-table-head">
                      <tr>
                        <th className="px-2.5 py-1.5">Time IST</th>
                        <th className="px-2.5 py-1.5">Setup</th>
                        <th className="px-2.5 py-1.5">Source</th>
                        <th className="px-2.5 py-1.5">Conf / Score</th>
                        <th className="px-2.5 py-1.5">Outcome</th>
                        <th className="px-2.5 py-1.5">Detail</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-terminal-border">
                      {autoStatus.recent_actions.slice(0, 10).map((act, idx) => (
                        <tr key={`${act.ts_utc}-${act.instrument}-${idx}`}>
                          <td className="px-2.5 py-1.5 text-terminal-muted whitespace-nowrap">
                            {act.ts_ist.slice(11, 19)}
                          </td>
                          <td className="px-2.5 py-1.5 font-semibold text-terminal-text">
                            {act.instrument} · {act.strategy_code}
                          </td>
                          <td className="px-2.5 py-1.5 text-terminal-secondary">{act.source}</td>
                          <td className="px-2.5 py-1.5 font-semibold text-sky-700">
                            {act.score_pct > 0 ? `${act.score_pct.toFixed(1)}%` : "-"}
                          </td>
                          <td className="px-2.5 py-1.5">
                            <span
                              className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold ${OUTCOME_BADGE_STYLES[act.status] ||
                                "bg-amber-50 border-amber-200 text-amber-800"
                                }`}
                            >
                              {act.status}
                            </span>
                          </td>
                          <td className="px-2.5 py-1.5 font-sans text-terminal-secondary">
                            {act.reason}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        )}

        <form
          onSubmit={submitOrder}
          className="terminal-card p-4 grid grid-cols-1 sm:grid-cols-6 gap-3 items-end text-xs font-mono"
        >
          <label className="space-y-1 sm:col-span-2">
            <span className="text-terminal-muted font-medium block">Option / Equity / Future</span>
            <input
              type="text"
              value={symbol}
              onChange={(e) => setSymbol(e.target.value)}
              className="terminal-input w-full"
            />
          </label>
          <label className="space-y-1">
            <span className="text-terminal-muted font-medium block">Holding Style</span>
            <select
              aria-label="Holding mode"
              value={holdingMode}
              onChange={(e) => setHoldingMode(e.target.value as "INTRADAY" | "SWING")}
              className="terminal-input w-full"
            >
              <option value="INTRADAY">INTRADAY (MIS)</option>
              <option value="SWING">SWING (NRML 1-5d)</option>
            </select>
          </label>
          <label className="space-y-1">
            <span className="text-terminal-muted font-medium block">Stop-Loss (₹)</span>
            <input
              type="text"
              value={stopLoss}
              onChange={(e) => setStopLoss(e.target.value)}
              className="terminal-input w-full"
            />
          </label>
          <label className="space-y-1">
            <span className="text-terminal-muted font-medium block">Target / Trail%</span>
            <div className="flex gap-1.5">
              <input
                type="text"
                aria-label="Target INR"
                value={target}
                onChange={(e) => setTarget(e.target.value)}
                className="terminal-input w-1/2"
              />
              <input
                type="text"
                aria-label="Trail SL %"
                value={trailingSlPct}
                onChange={(e) => setTrailingSlPct(e.target.value)}
                placeholder="Trail%"
                className="terminal-input w-1/2"
              />
            </div>
          </label>
          <button
            type="submit"
            disabled={!ready || !symbol || busy}
            className="inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-50 text-white font-sans font-semibold shadow-panel transition-colors"
          >
            <Activity className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Place 1-Lot Paper Buy</span>
          </button>
        </form>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="terminal-card overflow-x-auto">
            <div className="px-4 py-2.5 border-b border-terminal-border flex items-center justify-between gap-2 text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
              <span>Paper Positions</span>
              {lastSyncedIst && (
                <span className="text-[10px] font-normal text-sky-700 normal-case inline-flex items-center gap-1.5">
                  <span
                    className={`w-1.5 h-1.5 rounded-full ${wsConnected ? "bg-emerald-500 animate-pulse" : "bg-amber-500"}`}
                  />
                  {wsConnected ? "Real-Time WS" : "Polling"} · {lastSyncedIst} IST
                </span>
              )}
            </div>
            <table className="w-full text-left text-xs font-mono tabular-nums">
              <thead className="terminal-table-head">
                <tr>
                  <th className="px-3 py-2.5">Symbol</th>
                  <th className="px-3 py-2.5">Side / Qty</th>
                  <th className="px-3 py-2.5">Entry / LTP / MTM</th>
                  <th className="px-3 py-2.5">Status</th>
                  <th className="px-3 py-2.5">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border">
                {positions.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-3 py-6 text-center text-terminal-muted font-sans">
                      No paper positions open.
                    </td>
                  </tr>
                ) : (
                  positions.map((p) => {
                    const entryVal = Number(p.average_entry_price) * p.quantity;
                    const mtmVal = Number(p.unrealized_pnl_inr) || 0;
                    const mtmPct = entryVal > 0 ? (mtmVal / entryVal) * 100 : null;
                    return (
                      <tr key={p.id} className="hover:bg-terminal-surface/60 transition-colors">
                        <td className="px-3 py-2 font-semibold text-terminal-text">
                          <div>{p.trading_symbol}</div>
                          {(p.basket_id || p.holding_mode) && (
                            <div className="text-[10px] font-normal text-sky-700">
                              {p.holding_mode || "INTRADAY"}
                              {p.basket_id ? ` · Basket · ${p.strategy_code || "MULTI_LEG"}` : ""}
                            </div>
                          )}
                        </td>
                        <td className="px-3 py-2 text-terminal-secondary">
                          {p.side} × {p.quantity}
                        </td>
                        <td className="px-3 py-2 text-terminal-secondary">
                          <div>
                            ₹{p.average_entry_price} · LTP ₹{p.current_price}
                          </div>
                          <div className={`text-[10px] font-semibold ${pnlTone(p.status === "OPEN" ? p.unrealized_pnl_inr : (p.realized_pnl_inr ?? "0.00"))}`}>
                            {p.status === "OPEN" ? (
                              <>
                                MTM {formatInr(p.unrealized_pnl_inr, 2, { signed: true })}
                                {mtmPct !== null ? ` (${mtmPct >= 0 ? "+" : ""}${mtmPct.toFixed(2)}%)` : ""}
                              </>
                            ) : (
                              <>Realized {formatInr(p.realized_pnl_inr ?? "0.00", 2, { signed: true })}</>
                            )}
                          </div>
                        </td>
                        <td className="px-3 py-2 text-sky-700 font-semibold">
                          <div className="flex flex-wrap items-center gap-1">
                            <span>{p.status}</span>
                            {p.exit_reason && (
                              <span
                                className={`text-[10px] px-1 rounded border font-normal ${
                                  p.exit_reason === "THETA_STAGNATION_EXIT"
                                    ? "bg-amber-50 text-amber-800 border-amber-200"
                                    : "bg-slate-100 text-slate-700 border-slate-200"
                                }`}
                              >
                                {p.exit_reason}
                              </span>
                            )}
                            {p.breakeven_triggered ? (
                              <span className="text-[10px] px-1 rounded bg-emerald-50 text-emerald-700 border border-emerald-200">
                                BE+Chg Locked
                              </span>
                            ) : (
                              p.status === "OPEN" &&
                              p.stop_loss_price &&
                              p.initial_stop_loss_price &&
                              Number(p.stop_loss_price) !== Number(p.initial_stop_loss_price) && (
                                <span className="text-[10px] px-1 rounded bg-sky-50 text-sky-700 border border-sky-200">
                                  Half-Risk Cut
                                </span>
                              )
                            )}
                          </div>
                        </td>
                        <td className="px-3 py-2">
                          {p.status === "OPEN" && (
                            <div className="flex flex-wrap gap-1">
                              {!p.basket_id &&
                                !p.partial_exit_taken &&
                                p.quantity >= 2 * Math.max(1, p.lot_size ?? 1) && (
                                  <button
                                    type="button"
                                    onClick={() => partialExitPos(p.id)}
                                    className="px-2 py-0.5 rounded bg-sky-700 hover:bg-sky-800 text-white text-[11px] font-sans font-medium"
                                  >
                                    Scale 50%
                                  </button>
                                )}
                              {p.basket_id && (p.adjustment_count ?? 0) < 2 && (
                                <button
                                  type="button"
                                  onClick={() => rollBasketWing(p.basket_id!)}
                                  className="px-2 py-0.5 rounded bg-amber-700 hover:bg-amber-800 text-white text-[11px] font-sans font-medium"
                                >
                                  Roll Wing
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={() => (p.basket_id ? exitBasket(p.basket_id) : exitPos(p.id))}
                                className="px-2 py-0.5 rounded bg-rose-700 hover:bg-rose-800 text-white text-[11px] font-sans font-medium"
                              >
                                {p.basket_id ? "Exit Basket" : "Exit"}
                              </button>
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>

          <div className="terminal-card overflow-x-auto">
            <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
              Paper Orders
            </div>
            <table className="w-full text-left text-xs font-mono tabular-nums">
              <thead className="terminal-table-head">
                <tr>
                  <th className="px-3 py-2.5">Symbol</th>
                  <th className="px-3 py-2.5">Side</th>
                  <th className="px-3 py-2.5">Fill</th>
                  <th className="px-3 py-2.5">Price</th>
                  <th className="px-3 py-2.5">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border">
                {orders.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-3 py-6 text-center text-terminal-muted font-sans">
                      No paper orders placed.
                    </td>
                  </tr>
                ) : (
                  orders.map((o) => (
                    <tr key={o.id} className="hover:bg-terminal-surface/60 transition-colors">
                      <td className="px-3 py-2 font-semibold text-terminal-text">
                        {o.trading_symbol}
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">{o.side}</td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {o.filled_quantity}/{o.quantity}
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {o.average_fill_price ? `₹${o.average_fill_price}` : "-"}
                      </td>
                      <td className="px-3 py-2 font-semibold text-emerald-700">{o.status}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </AppShell>
  );
}
