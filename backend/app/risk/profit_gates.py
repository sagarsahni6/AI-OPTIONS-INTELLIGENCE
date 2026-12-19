"""Phase 4 profit machinery: expectancy hurdles, 3-sleeve budgets, IV/event gates, heat, drawdown ladder & stress."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import get_settings
from app.core.market_session import get_holiday_map
from app.core.time_utils import IST, to_ist, utc_now
from app.models.backtest import BacktestMetric, BacktestParameter, BacktestRun
from app.models.market_intel import MarketEventEntry
from app.models.risk import RiskEvent, RiskProfile
from app.models.shadow import ShadowCandidate
from app.models.trading import TradeJournal
from app.risk.portfolio_guard import lookup_correlation

SLEEVE_BUDGET_LIMITS: dict[str, dict[str, Decimal]] = {
    "CORE_PREMIUM": {
        "min_pct": Decimal("50.00"),
        "target_pct": Decimal("55.00"),
        "max_pct": Decimal("60.00"),
    },
    "WEEKLY_THETA": {
        "min_pct": Decimal("20.00"),
        "target_pct": Decimal("25.00"),
        "max_pct": Decimal("30.00"),
    },
    "DIRECTIONAL": {
        "min_pct": Decimal("15.00"),
        "target_pct": Decimal("20.00"),
        "max_pct": Decimal("25.00"),
    },
}

_DIRECTIONAL_CODES: frozenset[str] = frozenset(
    {
        "LONG_CALL_MOMENTUM",
        "LONG_PUT_MOMENTUM",
        "VWAP_BREAKOUT_SCALP",
        "BULL_CALL_SPREAD",
        "BEAR_PUT_SPREAD",
        "ORB_GAMMA_SCALP",
        "SWING_BULL_CALL_SPREAD",
        "SWING_BEAR_PUT_SPREAD",
        "FUTURES_MOMENTUM",
        "EQUITY_MOMENTUM",
        "VWAP_CPR_PULLBACK",
        "GAMMA_SQUEEZE_MOMENTUM",
        "EXPIRY_GAMMA_BLAST",
        "LOW_IV_BB_SQUEEZE_STRADDLE",
        "CALENDAR_IV_TERM_SPREAD",
        "PAIR_RELATIVE_STRENGTH_SPREAD",
    }
)

_WEEKLY_THETA_CODES: frozenset[str] = frozenset(
    {
        "EXPIRY_ZERO_DTE_DECAY",
        "MAX_PAIN_IRON_FLY",
    }
)

_CORE_PREMIUM_CODES: frozenset[str] = frozenset(
    {
        "BULL_PUT_SPREAD",
        "BEAR_CALL_SPREAD",
        "IRON_CONDOR",
        "IRON_BUTTERFLY",
        "DEFINED_RISK_STRANGLE",
        "SWING_THETA_CONDOR",
        "OI_WALL_CREDIT_SPREAD",
        "BROKEN_WING_BUTTERFLY",
        "SKEWED_IV_CREDIT_SPREAD",
        "MEAN_REVERSION_VWAP_CONDOR",
        "COVERED_CALL_INCOME",
    }
)

_MACRO_BLACKOUT_KEYWORDS: tuple[str, ...] = ("RBI", "MPC", "FOMC", "FED", "BUDGET", "ELECTION", "MONETARY POLICY")

PROFILE_TIER_STANDARD = "STANDARD"
PROFILE_TIER_SMALL_ACCOUNT = "SMALL_ACCOUNT"

# Structures capital-feasible at the ~₹25k tier under the small-account preset.
SMALL_ACCOUNT_25K_ALLOWED_CODES: frozenset[str] = frozenset(
    {
        "CALENDAR_IV_TERM_SPREAD",
        "IRON_BUTTERFLY",
        "MAX_PAIN_IRON_FLY",
        "EXPIRY_GAMMA_BLAST",
    }
)
SMALL_ACCOUNT_SCALP_CODES: frozenset[str] = frozenset({"VWAP_BREAKOUT_SCALP", "ORB_GAMMA_SCALP"})

# Veto code emitted when a scalp/0DTE candidate is blocked on the small-account
# tier for lack of shadow proof, and the settled-sample bar that lifts it.
SCALP_SHADOW_GATE_CODE = "SMALL_ACCOUNT_SCALP_0DTE_SHADOW_REQUIRED"
SCALP_SHADOW_REQUIRED_SAMPLES = 30


@dataclass(frozen=True)
class ShadowLedgerExpectancyStats:
    """Counterfactual expectancy from settled shadow-ledger candidates."""

    strategy_code: str
    sample_count: int
    net_expectancy_per_lot_inr: Decimal | None

    @property
    def shadow_proven(self) -> bool:
        return (
            self.sample_count >= SCALP_SHADOW_REQUIRED_SAMPLES
            and self.net_expectancy_per_lot_inr is not None
            and self.net_expectancy_per_lot_inr > Decimal("0")
        )


def _ledger_row_eligible(row: ShadowCandidate) -> bool:
    """A settled ledger row counts as scalp-gate evidence when the candidate
    was taken, or was vetoed *only* by the scalp shadow gate itself.

    Candidates vetoed for any other reason (cost coverage, EV hurdle, entry
    rules, ...) would not have traded even without the gate, so their
    counterfactual outcomes must not unlock it.
    """
    if row.decision == "TAKEN":
        return True
    if row.decision != "VETOED":
        return False
    vetoes = {str(v) for v in (row.veto_reasons or [])}
    return bool(vetoes) and vetoes <= {SCALP_SHADOW_GATE_CODE}


def ledger_expectancy_from_rows(
    rows: list[ShadowCandidate], *, strategy_code: str
) -> ShadowLedgerExpectancyStats:
    """Per-lot net expectancy over eligible settled ledger rows (pure)."""
    per_lot: list[Decimal] = []
    for row in rows:
        if row.status != "SETTLED" or row.net_pnl_inr is None or not _ledger_row_eligible(row):
            continue
        marks = row.settlement_marks or {}
        try:
            lots = int(marks.get("lots_settled") or 0)
        except (TypeError, ValueError):
            lots = 0
        lots = lots if lots > 0 else max(1, int(row.suggested_lots or 1))
        per_lot.append((row.net_pnl_inr / Decimal(lots)).quantize(Decimal("0.01")))
    expectancy = (
        (sum(per_lot, Decimal("0.00")) / Decimal(len(per_lot))).quantize(Decimal("0.01")) if per_lot else None
    )
    return ShadowLedgerExpectancyStats(
        strategy_code=strategy_code.strip().upper(),
        sample_count=len(per_lot),
        net_expectancy_per_lot_inr=expectancy,
    )


async def compute_shadow_ledger_expectancy_stats(
    db: AsyncSession,
    *,
    strategy_code: str,
    lookback_days: int = 90,
) -> ShadowLedgerExpectancyStats:
    """Settled counterfactual expectancy for one strategy from the shadow ledger.

    This is the evidence source for the small-account scalp/0DTE gate: blocked
    scalp candidates never execute, so they never produce TradeJournal rows —
    the ledger's settled counterfactuals are the only proof they can earn.
    """
    code = strategy_code.strip().upper()
    cutoff = utc_now() - timedelta(days=max(7, lookback_days))
    rows = list(
        (
            await db.scalars(
                select(ShadowCandidate)
                .where(
                    ShadowCandidate.strategy_code == code,
                    ShadowCandidate.status == "SETTLED",
                    ShadowCandidate.net_pnl_inr.is_not(None),
                    ShadowCandidate.exit_ts.is_not(None),
                    ShadowCandidate.exit_ts >= cutoff,
                )
                .order_by(desc(ShadowCandidate.exit_ts))
                .limit(500)
            )
        ).all()
    )
    return ledger_expectancy_from_rows(rows, strategy_code=code)


def is_small_account_profile(profile: RiskProfile | None) -> bool:
    return profile is not None and (getattr(profile, "profile_tier", "") or "").upper() == PROFILE_TIER_SMALL_ACCOUNT


def apply_small_account_preset(profile: RiskProfile) -> RiskProfile:
    """Apply the SMALL_ACCOUNT preset: 2%/trade cap, -4% daily hard stop, max 2 positions.

    Structure-level selectivity (100-pt width cap, credit floors, raised
    expectancy hurdle, 25k routing, scalp/0DTE shadow requirement) is enforced
    at candidate generation from the tier flag + capital.
    """
    profile.profile_tier = PROFILE_TIER_SMALL_ACCOUNT
    profile.risk_per_trade_pct = Decimal("2.00")
    profile.max_risk_per_trade_pct = Decimal("2.00")
    profile.scalping_risk_pct = Decimal("2.00")
    profile.intraday_risk_pct = Decimal("2.00")
    profile.swing_risk_pct = Decimal("2.00")
    profile.daily_loss_limit_pct = Decimal("4.00")
    profile.weekly_loss_limit_pct = Decimal("8.00")
    profile.max_simultaneous_positions = 2
    return profile


def apply_standard_preset(profile: RiskProfile) -> RiskProfile:
    """Restore STANDARD defaults (0.50%/trade, -2% daily limit)."""
    profile.profile_tier = PROFILE_TIER_STANDARD
    profile.risk_per_trade_pct = Decimal("0.50")
    profile.max_risk_per_trade_pct = Decimal("1.00")
    profile.scalping_risk_pct = Decimal("0.50")
    profile.intraday_risk_pct = Decimal("0.50")
    profile.swing_risk_pct = Decimal("0.50")
    profile.daily_loss_limit_pct = Decimal("2.00")
    profile.weekly_loss_limit_pct = Decimal("4.00")
    profile.max_simultaneous_positions = 2
    return profile


@dataclass(slots=True)
class StrategyExpectancyStats:
    strategy_code: str
    source: str  # SHADOW_JOURNAL | RECORDED_BACKTEST | HYBRID | NONE
    sample_count: int
    win_rate: Decimal | None
    avg_win_inr: Decimal | None
    avg_loss_inr: Decimal | None
    avg_charges_inr: Decimal
    avg_slippage_inr: Decimal
    net_expectancy_inr: Decimal | None
    backtest_expectancy_inr: Decimal | None


def is_short_vol_strategy(
    *,
    strategy_code: str | None = None,
    category: str | None = None,
    side: str | None = None,
    is_defined_risk: bool = True,
) -> bool:
    """Identify short-volatility / net-credit structures subject to IVP & macro blackout rules."""
    code = (strategy_code or "").strip().upper()
    cat = (category or "").strip().upper()
    if code in _DIRECTIONAL_CODES:
        return False
    if code in _WEEKLY_THETA_CODES or code in _CORE_PREMIUM_CODES:
        return True
    if "SELL" in cat or cat == "DEFINED_RISK_SELLING":
        return True
    if (side or "").strip().upper() == "SELL" and not is_defined_risk:
        return True
    return False


def classify_strategy_sleeve(
    *,
    strategy_code: str | None,
    category: str | None = None,
    trading_style: str | None = None,
    dte_days: int | None = None,
    is_short_vol: bool | None = None,
) -> str:
    """Assign each trade to CORE_PREMIUM (50-60%), WEEKLY_THETA (20-30%), or DIRECTIONAL (15-25%)."""
    code = (strategy_code or "").strip().upper()
    style = (trading_style or "").strip().upper()
    short_vol = (
        is_short_vol
        if is_short_vol is not None
        else is_short_vol_strategy(strategy_code=code, category=category)
    )
    if code in _DIRECTIONAL_CODES or not short_vol:
        return "DIRECTIONAL"
    if code in _WEEKLY_THETA_CODES:
        return "WEEKLY_THETA"
    if dte_days is not None and dte_days <= 7 and style != "SWING":
        return "WEEKLY_THETA"
    return "CORE_PREMIUM"


def group_logical_journal_trades(rows: list[TradeJournal]) -> list[dict[str, Any]]:
    """Collapse multi-leg basket journal rows into single logical trades."""
    grouped: dict[str, list[TradeJournal]] = {}
    for row in rows:
        snap = row.decision_snapshot or {}
        b_key = str(snap.get("basket_id") or "").strip()
        if b_key:
            gid = f"basket:{b_key}"
        elif row.entry_ts is not None and any(
            tag in (row.strategy_code or "").upper()
            for tag in ("SPREAD", "CONDOR", "BUTTERFLY", "STRANGLE", "STRADDLE", "IRON_FLY", "DECAY")
        ):
            bucket_ts = int(row.entry_ts.timestamp() // 5)
            gid = f"legacy:{row.user_id}:{row.underlying_name}:{(row.strategy_code or '').upper()}:{bucket_ts}"
        else:
            gid = f"single:{row.id}"
        grouped.setdefault(gid, []).append(row)

    trades: list[dict[str, Any]] = []
    for _gid, legs in grouped.items():
        head = legs[0]
        net_pnl = sum((r.net_pnl_inr for r in legs), Decimal("0.00"))
        charges = sum((r.charges_inr for r in legs), Decimal("0.00"))
        slippage = sum((r.slippage_inr for r in legs), Decimal("0.00"))
        gross_pnl = (net_pnl + charges + slippage).quantize(Decimal("0.01"))
        entry_candidates = [r.entry_ts for r in legs if r.entry_ts is not None]
        exit_candidates = [r.exit_ts for r in legs if r.exit_ts is not None]
        trades.append(
            {
                "strategy_code": (head.strategy_code or "UNKNOWN").upper(),
                "market_regime": (head.market_regime or "UNKNOWN").upper(),
                "underlying_name": (head.underlying_name or "").upper(),
                "execution_mode": (head.execution_mode or "PAPER").upper(),
                "outcome_status": (head.outcome_status or "").upper(),
                "net_pnl_inr": net_pnl.quantize(Decimal("0.01")),
                "gross_pnl_inr": gross_pnl,
                "charges_inr": charges.quantize(Decimal("0.01")),
                "slippage_inr": slippage.quantize(Decimal("0.01")),
                "entry_ts": min(entry_candidates) if entry_candidates else None,
                "exit_ts": max(exit_candidates) if exit_candidates else None,
                "is_win": net_pnl > Decimal("0.00") or (net_pnl == Decimal("0.00") and head.outcome_status == "WIN"),
                "legs": legs,
            }
        )
    return trades


async def compute_strategy_expectancy_stats(
    db: AsyncSession,
    *,
    strategy_code: str,
    lookback_days: int = 90,
    default_slippage_inr: Decimal = Decimal("0.00"),
) -> StrategyExpectancyStats:
    """Compute post-cost expectancy from resolved shadow/live journal outcomes and recorded backtests."""
    code = strategy_code.strip().upper()
    cutoff = utc_now() - timedelta(days=max(7, lookback_days))
    j_rows = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(
                    TradeJournal.strategy_code == code,
                    TradeJournal.outcome_status != "REJECTED",
                    TradeJournal.exit_ts.is_not(None),
                    TradeJournal.exit_ts >= cutoff,
                )
                .order_by(desc(TradeJournal.exit_ts))
                .limit(500)
            )
        ).all()
    )
    logical = group_logical_journal_trades(j_rows)
    n_trades = len(logical)

    j_win_rate: Decimal | None = None
    j_avg_win: Decimal | None = None
    j_avg_loss: Decimal | None = None
    j_avg_charges = Decimal("0.00")
    j_avg_slippage = Decimal("0.00")
    j_ev: Decimal | None = None
    if n_trades > 0:
        wins = [tr["net_pnl_inr"] for tr in logical if tr["net_pnl_inr"] > Decimal("0.00")]
        losses = [abs(tr["net_pnl_inr"]) for tr in logical if tr["net_pnl_inr"] <= Decimal("0.00")]
        j_win_rate = (Decimal(len(wins)) / Decimal(n_trades)).quantize(Decimal("0.0001"))
        j_avg_win = (
            (sum(wins, Decimal("0.00")) / Decimal(len(wins))).quantize(Decimal("0.01"))
            if wins
            else Decimal("0.00")
        )
        j_avg_loss = (
            (sum(losses, Decimal("0.00")) / Decimal(len(losses))).quantize(Decimal("0.01"))
            if losses
            else Decimal("0.00")
        )
        j_avg_charges = (sum((tr["charges_inr"] for tr in logical), Decimal("0.00")) / Decimal(n_trades)).quantize(
            Decimal("0.01")
        )
        j_avg_slippage = (sum((tr["slippage_inr"] for tr in logical), Decimal("0.00")) / Decimal(n_trades)).quantize(
            Decimal("0.01")
        )
        # Deduct modeled slippage only when journal rows had no recorded slippage yet
        extra_slip = default_slippage_inr if j_avg_slippage == Decimal("0.00") else Decimal("0.00")
        raw_j_ev = (j_win_rate * j_avg_win) - ((Decimal("1.00") - j_win_rate) * j_avg_loss) - extra_slip
        j_ev = raw_j_ev.quantize(Decimal("0.01"))

    # Inspect non-synthetic recorded backtest runs for baseline expectancy
    bt_ev: Decimal | None = None
    bt_rows = (
        await db.execute(
            select(BacktestRun, BacktestParameter, BacktestMetric)
            .join(BacktestParameter, BacktestParameter.backtest_run_id == BacktestRun.id)
            .join(BacktestMetric, BacktestMetric.backtest_run_id == BacktestRun.id)
            .where(
                BacktestRun.status == "COMPLETED",
                BacktestRun.is_synthetic.is_(False),
            )
            .order_by(desc(BacktestRun.completed_at), desc(BacktestRun.created_at))
            .limit(30)
        )
    ).all()
    for _run, param, metric in bt_rows:
        sp = param.strategy_params or {}
        if str(sp.get("strategy_code") or "").upper() == code and int(metric.total_trades or 0) >= 10:
            bt_ev = Decimal(str(metric.expectancy_inr)).quantize(Decimal("0.01"))
            break

    if n_trades >= 10 and j_ev is not None and bt_ev is not None:
        eff_ev = min(j_ev, bt_ev)
        source = "HYBRID"
    elif n_trades >= 10 and j_ev is not None:
        eff_ev = j_ev
        source = "SHADOW_JOURNAL"
    elif bt_ev is not None:
        eff_ev = bt_ev
        source = "RECORDED_BACKTEST"
    elif n_trades >= 1 and j_ev is not None:
        eff_ev = j_ev
        source = "SHADOW_JOURNAL"
    else:
        eff_ev = None
        source = "NONE"

    return StrategyExpectancyStats(
        strategy_code=code,
        source=source,
        sample_count=n_trades,
        win_rate=j_win_rate,
        avg_win_inr=j_avg_win,
        avg_loss_inr=j_avg_loss,
        avg_charges_inr=j_avg_charges,
        avg_slippage_inr=j_avg_slippage,
        net_expectancy_inr=eff_ev,
        backtest_expectancy_inr=bt_ev,
    )


def evaluate_net_expectancy_hurdle(
    *,
    expected_value_inr: Decimal | None,
    max_loss_inr: Decimal,
    min_ratio: Decimal | None = None,
) -> tuple[bool, Decimal, Decimal | None, str]:
    """Enforce Phase 4 Rule 1: EV >= 0.15 * max_loss after full costs."""
    ratio_req = min_ratio if min_ratio is not None else get_settings().min_expectancy_to_max_loss_ratio
    if max_loss_inr <= Decimal("0"):
        return False, Decimal("0.00"), None, "INVALID_MAX_LOSS_FOR_EXPECTANCY"
    hurdle = (max_loss_inr * ratio_req).quantize(Decimal("0.01"))
    if expected_value_inr is None:
        return False, hurdle, None, f"MISSING_EXPECTANCY_HURDLE_{hurdle}"
    actual_ratio = (expected_value_inr / max_loss_inr).quantize(Decimal("0.0001"))
    passed = expected_value_inr >= hurdle
    detail = (
        f"ev={expected_value_inr}, hurdle={hurdle} ({ratio_req * 100:.0f}% of max_loss {max_loss_inr}), "
        f"ratio={actual_ratio}"
    )
    return passed, hurdle, actual_ratio, detail


def evaluate_cost_coverage_gate(
    *,
    round_trip_charges_inr: Decimal,
    slippage_estimate_inr: Decimal,
    target_profit_inr: Decimal | None,
    max_cost_ratio: Decimal | None = None,
) -> tuple[bool, Decimal | None, str]:
    """Reject candidates whose friction eats too much of the target profit.

    ``slippage_estimate_inr`` is the one-way (entry) slippage estimate; the
    gate charges it twice (entry + exit). It fails when round-trip charges +
    2x slippage exceed ``max_cost_ratio`` (default 15%) of the managed
    target profit — at small capital these trades are structurally
    negative-expectancy regardless of direction.
    """
    ratio_cap = max_cost_ratio if max_cost_ratio is not None else get_settings().cost_coverage_max_ratio
    total_cost = (round_trip_charges_inr + (slippage_estimate_inr * Decimal("2"))).quantize(Decimal("0.01"))
    if target_profit_inr is None or target_profit_inr <= Decimal("0"):
        return False, None, f"COST_COVERAGE_TOO_LOW target_profit_unavailable costs={total_cost}"
    ratio = (total_cost / target_profit_inr).quantize(Decimal("0.0001"))
    passed = ratio <= ratio_cap
    detail = (
        f"COST_COVERAGE_TOO_LOW costs={total_cost} (charges={round_trip_charges_inr} "
        f"+ 2x_slippage={slippage_estimate_inr * Decimal('2')}) target_profit={target_profit_inr} "
        f"ratio={ratio} cap={ratio_cap}"
    )
    return passed, ratio, detail


def _load_calibrated_probability_fn() -> Any | None:
    """Return S2's calibrated_probability callable when available, else None."""
    try:
        from app.shadow.calibration import calibrated_probability
    except Exception:
        return None
    return calibrated_probability


def evaluate_calibrated_expectancy_gate(
    *,
    features: dict[str, Any],
    win_inr: Decimal,
    loss_inr: Decimal,
    round_trip_cost_inr: Decimal,
    max_loss_inr: Decimal,
    min_ratio: Decimal | None = None,
) -> dict[str, Any]:
    """Gate on calibrated EV after costs when a calibration model is available.

    Returns calibration_status UNAVAILABLE (and no veto) when the calibration
    module is absent or declines to score; the caller then applies the
    existing model-EV hurdle and records the unavailable status.
    """
    result: dict[str, Any] = {
        "calibration_status": "UNAVAILABLE",
        "calibrated_probability": None,
        "calibrated_ev_inr": None,
        "passed": True,
        "detail": "calibration unavailable; model-EV hurdle applies",
    }
    fn = _load_calibrated_probability_fn()
    if fn is None:
        return result
    try:
        raw = fn(features)
    except Exception:
        return result
    prob: float | None = None
    if isinstance(raw, dict):
        raw_prob = raw.get("probability", raw.get("calibrated_probability"))
        prob = float(raw_prob) if raw_prob is not None else None
    elif raw is not None:
        prob = float(raw)
    if prob is None or not (0.0 <= prob <= 1.0):
        return result
    p = Decimal(str(prob))
    calibrated_ev = (p * win_inr - (Decimal("1") - p) * loss_inr - round_trip_cost_inr).quantize(Decimal("0.01"))
    passed, _hurdle, _ratio, detail = evaluate_net_expectancy_hurdle(
        expected_value_inr=calibrated_ev,
        max_loss_inr=max_loss_inr,
        min_ratio=min_ratio,
    )
    result.update(
        {
            "calibration_status": "AVAILABLE",
            "calibrated_probability": prob,
            "calibrated_ev_inr": calibrated_ev,
            "passed": passed,
            "detail": f"calibrated_p={prob:.4f} calibrated_ev={calibrated_ev} {detail}",
        }
    )
    return result


@dataclass(slots=True)
class RegimeExpectancyStats:
    strategy_code: str
    market_regime: str
    cell_sample_count: int
    cell_expectancy_inr: Decimal | None
    strategy_expectancy_inr: Decimal | None
    shrunk_expectancy_inr: Decimal | None
    trusted: bool
    source: str  # REGIME_SHRUNK | STRATEGY_LEVEL | NONE


async def compute_regime_conditional_expectancy(
    db: AsyncSession,
    *,
    strategy_code: str,
    market_regime: str,
    strategy_stats: StrategyExpectancyStats | None = None,
    lookback_days: int = 180,
    min_cell_n: int | None = None,
    shrinkage_k: int | None = None,
) -> RegimeExpectancyStats:
    """Per-(strategy x regime) expectancy with hierarchical shrinkage.

    The regime cell estimate is shrunk toward the strategy-level expectancy
    with weight n/(n+k). Cells below ``min_cell_n`` (default 50) are not
    trusted: the strategy-level expectancy is returned instead, and when that
    is also unavailable the caller falls back to model EV.
    """
    settings = get_settings()
    min_n = min_cell_n if min_cell_n is not None else settings.regime_expectancy_min_cell_n
    k = shrinkage_k if shrinkage_k is not None else settings.regime_expectancy_shrinkage_k
    code = strategy_code.strip().upper()
    regime_key = market_regime.strip().upper()
    cutoff = utc_now() - timedelta(days=max(7, lookback_days))
    j_rows = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(
                    TradeJournal.strategy_code == code,
                    TradeJournal.outcome_status != "REJECTED",
                    TradeJournal.exit_ts.is_not(None),
                    TradeJournal.exit_ts >= cutoff,
                )
                .order_by(desc(TradeJournal.exit_ts))
                .limit(1000)
            )
        ).all()
    )
    logical = group_logical_journal_trades(j_rows)
    cell = [tr for tr in logical if tr["market_regime"] == regime_key]
    cell_n = len(cell)
    cell_ev: Decimal | None = None
    if cell_n > 0:
        cell_ev = (sum((tr["net_pnl_inr"] for tr in cell), Decimal("0.00")) / Decimal(cell_n)).quantize(
            Decimal("0.01")
        )
    strategy_ev = strategy_stats.net_expectancy_inr if strategy_stats is not None else None
    if strategy_ev is None and logical:
        strategy_ev = (sum((tr["net_pnl_inr"] for tr in logical), Decimal("0.00")) / Decimal(len(logical))).quantize(
            Decimal("0.01")
        )

    if cell_ev is not None and cell_n >= min_n:
        if strategy_ev is not None:
            weight = Decimal(cell_n) / Decimal(cell_n + max(1, k))
            shrunk = (weight * cell_ev + (Decimal("1") - weight) * strategy_ev).quantize(Decimal("0.01"))
        else:
            shrunk = cell_ev
        return RegimeExpectancyStats(
            strategy_code=code,
            market_regime=regime_key,
            cell_sample_count=cell_n,
            cell_expectancy_inr=cell_ev,
            strategy_expectancy_inr=strategy_ev,
            shrunk_expectancy_inr=shrunk,
            trusted=True,
            source="REGIME_SHRUNK",
        )
    return RegimeExpectancyStats(
        strategy_code=code,
        market_regime=regime_key,
        cell_sample_count=cell_n,
        cell_expectancy_inr=cell_ev,
        strategy_expectancy_inr=strategy_ev,
        shrunk_expectancy_inr=strategy_ev,
        trusted=False,
        source="STRATEGY_LEVEL" if strategy_ev is not None else "NONE",
    )


def evaluate_iv_regime_gate(
    *,
    is_short_vol: bool,
    iv_percentile: Decimal | float | None,
    iv_history_status: str | None = None,
    require_valid_ivp_for_short_vol: bool = True,
    full_min: float | None = None,
    half_min: float | None = None,
) -> dict[str, Any]:
    """Phase 4 Rule 3: IVP > 60 -> 1.0x short-vol, 30..60 -> 0.5x short-vol, < 30 -> debit-only."""
    if not is_short_vol:
        return {
            "allowed": True,
            "size_multiplier": Decimal("1.00"),
            "regime_band": "DIRECTIONAL_DEBIT",
            "reason": "OK",
        }

    settings = get_settings()
    hi_min = full_min if full_min is not None else settings.ivp_short_vol_full_min
    mid_min = half_min if half_min is not None else settings.ivp_short_vol_half_min

    iv_status = (iv_history_status or "").strip().upper()
    if iv_percentile is None or (iv_status and iv_status not in {"VALID", "AVAILABLE"}):
        if not require_valid_ivp_for_short_vol:
            return {
                "allowed": True,
                "size_multiplier": Decimal("0.50"),
                "regime_band": "IVP_MISSING_CAUTIOUS_HALF",
                "reason": f"IVP missing/invalid ({iv_status or 'NONE'}); cautious half-size",
            }
        return {
            "allowed": False,
            "size_multiplier": Decimal("0.00"),
            "regime_band": "IVP_UNAVAILABLE",
            "reason": f"IV_REGIME_UNAVAILABLE ({iv_status or 'NONE'}): short-vol requires VALID IVP",
        }

    ivp_f = float(iv_percentile)
    if ivp_f > hi_min:
        return {
            "allowed": True,
            "size_multiplier": Decimal("1.00"),
            "regime_band": "HIGH_IVP_FULL_SHORT_VOL",
            "reason": f"IVP={ivp_f:.1f}% > {hi_min:.0f}% (full short-vol allowed)",
        }
    if ivp_f >= mid_min:
        return {
            "allowed": True,
            "size_multiplier": Decimal("0.50"),
            "regime_band": "MID_IVP_HALF_SHORT_VOL",
            "reason": f"IVP={ivp_f:.1f}% in [{mid_min:.0f}%, {hi_min:.0f}%] (half-size short-vol)",
        }
    return {
        "allowed": False,
        "size_multiplier": Decimal("0.00"),
        "regime_band": "LOW_IVP_DEBIT_ONLY",
        "reason": f"IVP={ivp_f:.1f}% < {mid_min:.0f}%: premium selling blocked (debit-only regime)",
    }


async def evaluate_short_vol_event_blackout(
    db: AsyncSession,
    *,
    as_of_utc: datetime | None = None,
    underlying_name: str | None = None,
    is_short_vol: bool = True,
    is_explicit_event_structure: bool = False,
    blackout_days: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Block new short-vol within N days (default 2) of RBI/FOMC/Budget unless explicit event structure."""
    if not is_short_vol or is_explicit_event_structure:
        return False, []
    days_win = blackout_days if blackout_days is not None else get_settings().short_vol_event_blackout_days
    now_ist = to_ist(as_of_utc or utc_now())
    today_ist = now_ist.date()
    end_ist = today_ist + timedelta(days=max(0, days_win))
    u_key = underlying_name.strip().upper() if underlying_name else None

    rows = (
        await db.scalars(
            select(MarketEventEntry).where(
                MarketEventEntry.event_date >= today_ist,
                MarketEventEntry.event_date <= end_ist,
                MarketEventEntry.is_active.is_(True),
            )
        )
    ).all()

    hits: list[dict[str, Any]] = []
    for ev in rows:
        syms = [str(s).strip().upper() for s in (getattr(ev, "affected_symbols", None) or []) if str(s).strip()]
        if syms and u_key and u_key not in syms:
            continue
        blob = f"{ev.category} {ev.title} {ev.notes or ''}".upper()
        is_macro = any(kw in blob for kw in _MACRO_BLACKOUT_KEYWORDS) or ev.category.upper() in {
            "RBI_MPC",
            "RBI",
            "FOMC",
            "BUDGET",
            "MACRO",
            "CENTRAL_BANK",
        }
        if not is_macro and not ev.block_new_trades:
            continue
        hits.append(
            {
                "id": str(ev.id),
                "title": ev.title,
                "category": ev.category,
                "event_date": ev.event_date.isoformat(),
                "days_away": (ev.event_date - today_ist).days,
            }
        )
    return len(hits) > 0, hits


def compute_drawdown_ladder_state(
    *,
    current_equity_inr: Decimal,
    peak_equity_inr: Decimal,
    peak_drawdown_halved: bool,
    daily_pnl_inr: Decimal,
    weekly_pnl_inr: Decimal,
) -> dict[str, Any]:
    """Enforce Phase 4 Drawdown Ladder: -2% day 0.5x, -3% day stop, -6% week stop, -10% peak 0.5x until -5%."""
    eff_eq = max(Decimal("1.00"), current_equity_inr)
    new_peak = max(peak_equity_inr, current_equity_inr, eff_eq).quantize(Decimal("0.01"))
    daily_pnl_pct = (daily_pnl_inr / eff_eq * Decimal("100")).quantize(Decimal("0.01"))
    weekly_pnl_pct = (weekly_pnl_inr / eff_eq * Decimal("100")).quantize(Decimal("0.01"))
    peak_dd_pct = (((current_equity_inr - new_peak) / new_peak) * Decimal("100")).quantize(Decimal("0.01"))

    stop_day = daily_pnl_pct <= Decimal("-3.00")
    stop_week = weekly_pnl_pct <= Decimal("-6.00")
    daily_half = (not stop_day) and daily_pnl_pct <= Decimal("-2.00")

    new_peak_halved = bool(peak_drawdown_halved)
    if peak_dd_pct <= Decimal("-10.00"):
        new_peak_halved = True
    elif new_peak_halved and peak_dd_pct > Decimal("-5.00"):
        new_peak_halved = False

    reasons: list[str] = []
    size_mult = Decimal("1.00")
    if stop_day:
        reasons.append(f"DRAWDOWN_STOP_DAY ({daily_pnl_pct}% <= -3.00%)")
        size_mult = Decimal("0.00")
    if stop_week:
        reasons.append(f"DRAWDOWN_STOP_WEEK ({weekly_pnl_pct}% <= -6.00%)")
        size_mult = Decimal("0.00")
    if not stop_day and not stop_week:
        if daily_half:
            reasons.append(f"DRAWDOWN_HALF_DAY ({daily_pnl_pct}% <= -2.00%)")
            size_mult = min(size_mult, Decimal("0.50"))
        if new_peak_halved:
            reasons.append(f"PEAK_DRAWDOWN_HALF ({peak_dd_pct}% <= -10% latched until > -5%)")
            size_mult = min(size_mult, Decimal("0.50"))

    return {
        "trading_halted": stop_day or stop_week,
        "stop_day": stop_day,
        "stop_week": stop_week,
        "daily_half_size": daily_half,
        "peak_drawdown_halved": new_peak_halved,
        "peak_equity_inr": new_peak,
        "peak_drawdown_pct": peak_dd_pct,
        "daily_pnl_pct": daily_pnl_pct,
        "weekly_pnl_pct": weekly_pnl_pct,
        "size_multiplier": size_mult,
        "reasons": reasons,
    }


def compute_portfolio_heat_summary(
    open_risk_items: list[dict[str, Any]],
    *,
    broker_equity_inr: Decimal,
    correlation_matrix: dict[str, dict[str, float]] | None = None,
    candidate_item: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute portfolio heat (<= 6%) and 3-sleeve utilization with correlated short-vol at 1.0x cluster weight."""
    settings = get_settings()
    eq = max(Decimal("1.00"), broker_equity_inr)
    heat_limit_pct = settings.portfolio_heat_limit_pct
    total_budget_inr = (eq * heat_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
    matrix = correlation_matrix or {}

    all_items = list(open_risk_items)
    if candidate_item is not None:
        all_items.append(candidate_item)

    sleeve_totals: dict[str, Decimal] = {
        "CORE_PREMIUM": Decimal("0.00"),
        "WEEKLY_THETA": Decimal("0.00"),
        "DIRECTIONAL": Decimal("0.00"),
    }
    zero_dte_heat = Decimal("0.00")

    # Collapse per-basket multi-leg risks once and track correlated short-vol clusters at full weight
    logical_entries: list[dict[str, Any]] = []
    by_basket: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(all_items):
        b_id = item.get("basket_id")
        risk = max(Decimal("0.00"), Decimal(str(item.get("risk_inr") or "0.00")))
        sleeve = str(item.get("sleeve") or "DIRECTIONAL").upper()
        if sleeve not in sleeve_totals:
            sleeve = "DIRECTIONAL"
        u = str(item.get("underlying_name") or "").strip().upper()
        short_v = bool(item.get("is_short_vol"))
        is_0dte = bool(item.get("is_zero_dte"))

        if b_id:
            b_key = f"basket:{b_id}"
            slot = by_basket.setdefault(
                b_key,
                {
                    "underlying_name": u,
                    "risk_inr": Decimal("0.00"),
                    "sleeve": sleeve,
                    "is_short_vol": short_v,
                    "is_zero_dte": is_0dte,
                    "explicit_basket_risk": item.get("explicit_basket_risk"),
                },
            )
            slot["risk_inr"] += risk
            slot["is_short_vol"] = slot["is_short_vol"] or short_v
            slot["is_zero_dte"] = slot["is_zero_dte"] or is_0dte
            if item.get("explicit_basket_risk") is not None:
                slot["explicit_basket_risk"] = max(
                    Decimal("0.00"), Decimal(str(item["explicit_basket_risk"]))
                )
        else:
            logical_entries.append(
                {
                    "id": f"single:{idx}",
                    "underlying_name": u,
                    "risk_inr": risk,
                    "sleeve": sleeve,
                    "is_short_vol": short_v,
                    "is_zero_dte": is_0dte,
                }
            )

    for b_key, b_val in by_basket.items():
        b_risk = b_val["explicit_basket_risk"] if b_val["explicit_basket_risk"] is not None else b_val["risk_inr"]
        logical_entries.append(
            {
                "id": b_key,
                "underlying_name": b_val["underlying_name"],
                "risk_inr": b_risk,
                "sleeve": b_val["sleeve"],
                "is_short_vol": b_val["is_short_vol"],
                "is_zero_dte": b_val["is_zero_dte"],
            }
        )

    short_vol_items = [x for x in logical_entries if x["is_short_vol"]]
    other_items = [x for x in logical_entries if not x["is_short_vol"]]

    # Group correlated short-vol trades into single-linkage clusters counted once at full max/combined cluster weight
    sv_heat = Decimal("0.00")
    if short_vol_items:
        visited = [False] * len(short_vol_items)
        for i in range(len(short_vol_items)):
            if visited[i]:
                continue
            stack = [i]
            visited[i] = True
            cluster: list[dict[str, Any]] = []
            while stack:
                cur = stack.pop()
                cluster.append(short_vol_items[cur])
                for j in range(len(short_vol_items)):
                    if visited[j]:
                        continue
                    corr = lookup_correlation(
                        matrix,
                        short_vol_items[cur]["underlying_name"],
                        short_vol_items[j]["underlying_name"],
                    )
                    if corr >= 0.78:
                        visited[j] = True
                        stack.append(j)
            # Correlated short-vol cluster is counted once at full cumulative weight (no diversification haircut)
            sv_heat += sum((c["risk_inr"] for c in cluster), Decimal("0.00"))

    other_heat = sum((x["risk_inr"] for x in other_items), Decimal("0.00"))
    total_heat_inr = (sv_heat + other_heat).quantize(Decimal("0.01"))
    for entry in logical_entries:
        sleeve_totals[entry["sleeve"]] += entry["risk_inr"]
        if entry["is_zero_dte"]:
            zero_dte_heat += entry["risk_inr"]

    projected_heat_pct = (total_heat_inr / eq * Decimal("100")).quantize(Decimal("0.01"))
    zero_dte_heat_pct = (zero_dte_heat / eq * Decimal("100")).quantize(Decimal("0.01"))

    sleeve_report: dict[str, dict[str, Any]] = {}
    sleeve_breaches: list[str] = []
    for sl_name, bounds in SLEEVE_BUDGET_LIMITS.items():
        used = sleeve_totals[sl_name].quantize(Decimal("0.01"))
        cap_inr = (total_budget_inr * bounds["max_pct"] / Decimal("100")).quantize(Decimal("0.01"))
        used_share = (
            (used / total_budget_inr * Decimal("100")).quantize(Decimal("0.01"))
            if total_budget_inr > Decimal("0")
            else Decimal("0.00")
        )
        ok = used <= cap_inr
        if not ok:
            sleeve_breaches.append(f"{sl_name} ({used} > {cap_inr} max {bounds['max_pct']}%)")
        sleeve_report[sl_name] = {
            "used_risk_inr": str(used),
            "budget_cap_inr": str(cap_inr),
            "target_share_pct": str(bounds["target_pct"]),
            "max_share_pct": str(bounds["max_pct"]),
            "actual_share_of_budget_pct": str(used_share),
            "within_budget": ok,
        }

    return {
        "broker_equity_inr": str(eq.quantize(Decimal("0.01"))),
        "total_heat_inr": str(total_heat_inr),
        "projected_heat_pct": projected_heat_pct,
        "heat_limit_pct": heat_limit_pct,
        "within_heat_limit": projected_heat_pct <= heat_limit_pct,
        "zero_dte_heat_inr": str(zero_dte_heat.quantize(Decimal("0.01"))),
        "zero_dte_heat_pct": zero_dte_heat_pct,
        "zero_dte_budget_pct": settings.zero_dte_risk_budget_pct,
        "within_zero_dte_budget": zero_dte_heat_pct <= settings.zero_dte_risk_budget_pct,
        "sleeves": sleeve_report,
        "sleeve_breaches": sleeve_breaches,
    }


def evaluate_portfolio_stress_panel(
    *,
    net_delta: float,
    net_gamma: float,
    net_vega: float,
    net_theta_per_day: float,
    spot_ref_price: float,
    open_risk_at_sl_inr: float,
    broker_equity_inr: Decimal,
    spot_shocks_pct: tuple[float, ...] = (-5.0, -3.0, -2.0, 2.0, 3.0, 5.0),
    vol_shock_pts: float = 10.0,
) -> dict[str, Any]:
    """Compute pre-trade & per-minute stress matrix (spot +-2/3/5%, vol +10pts, gap-through-stop) & Greek caps."""
    settings = get_settings()
    eq_f = max(1.0, float(broker_equity_inr))
    ref_spot = max(100.0, float(spot_ref_price))

    scenarios: list[dict[str, Any]] = []
    worst_loss = 0.0
    for mv_pct in spot_shocks_pct:
        d_s = ref_spot * (mv_pct / 100.0)
        pnl_spot = (net_delta * d_s) + (0.5 * net_gamma * (d_s**2))
        scenarios.append(
            {
                "scenario": f"SPOT_{mv_pct:+.0f}PCT",
                "spot_shock_pct": mv_pct,
                "vol_shock_pts": 0.0,
                "estimated_pnl_inr": f"{pnl_spot:.2f}",
            }
        )
        worst_loss = max(worst_loss, -pnl_spot)

    pnl_vol10 = net_vega * vol_shock_pts
    scenarios.append(
        {
            "scenario": "VOL_+10PTS",
            "spot_shock_pct": 0.0,
            "vol_shock_pts": vol_shock_pts,
            "estimated_pnl_inr": f"{pnl_vol10:.2f}",
        }
    )
    worst_loss = max(worst_loss, -pnl_vol10)

    # Crash combination: spot -3% + vol +10pts
    d_s_crash = ref_spot * (-0.03)
    pnl_crash = (net_delta * d_s_crash) + (0.5 * net_gamma * (d_s_crash**2)) + pnl_vol10
    scenarios.append(
        {
            "scenario": "SPOT_-3PCT_VOL_+10PTS",
            "spot_shock_pct": -3.0,
            "vol_shock_pts": vol_shock_pts,
            "estimated_pnl_inr": f"{pnl_crash:.2f}",
        }
    )
    worst_loss = max(worst_loss, -pnl_crash)

    # Gap-through-stop shock (2.25x SL distance adverse overnight/gap slip)
    pnl_gap = -abs(float(open_risk_at_sl_inr)) * 2.25
    scenarios.append(
        {
            "scenario": "GAP_THROUGH_STOP_2.25X",
            "spot_shock_pct": -3.0,
            "vol_shock_pts": vol_shock_pts,
            "estimated_pnl_inr": f"{pnl_gap:.2f}",
        }
    )
    worst_loss = max(worst_loss, -pnl_gap)

    worst_loss_pct = round((worst_loss / eq_f) * 100.0, 2)
    max_stress_pct = float(settings.portfolio_max_stress_loss_pct)

    greek_breaches: list[str] = []
    if abs(net_delta) > settings.portfolio_max_abs_delta:
        greek_breaches.append(f"DELTA {net_delta:+.1f} > ±{settings.portfolio_max_abs_delta:.0f}")
    if abs(net_gamma) > settings.portfolio_max_abs_gamma:
        greek_breaches.append(f"GAMMA {net_gamma:+.2f} > ±{settings.portfolio_max_abs_gamma:.1f}")
    if abs(net_vega) > settings.portfolio_max_abs_vega:
        greek_breaches.append(f"VEGA {net_vega:+.1f} > ±{settings.portfolio_max_abs_vega:.0f}")
    if net_theta_per_day < settings.portfolio_min_theta_per_day:
        greek_breaches.append(f"THETA {net_theta_per_day:+.1f} < {settings.portfolio_min_theta_per_day:.0f}/day")
    if worst_loss_pct > max_stress_pct:
        greek_breaches.append(f"STRESS_LOSS {worst_loss_pct:.2f}% > {max_stress_pct:.2f}%")

    return {
        "scenarios": scenarios,
        "worst_stress_loss_inr": f"{worst_loss:.2f}",
        "worst_stress_loss_pct": f"{worst_loss_pct:.2f}",
        "max_stress_loss_pct": f"{max_stress_pct:.2f}",
        "net_greeks": {
            "delta": f"{net_delta:.2f}",
            "gamma": f"{net_gamma:.4f}",
            "vega_per_1pct": f"{net_vega:.2f}",
            "theta_per_day": f"{net_theta_per_day:.2f}",
        },
        "limits": {
            "max_abs_delta": settings.portfolio_max_abs_delta,
            "max_abs_gamma": settings.portfolio_max_abs_gamma,
            "max_abs_vega": settings.portfolio_max_abs_vega,
            "min_theta_per_day": settings.portfolio_min_theta_per_day,
            "max_stress_loss_pct": max_stress_pct,
        },
        "passed": len(greek_breaches) == 0,
        "breaches": greek_breaches,
    }


def next_nse_trading_date(from_date: date | None = None) -> date:
    """Return the next NSE session date strictly after from_date, skipping weekends & holidays."""
    ref = from_date or utc_now().astimezone(IST).date()
    holidays = set(get_holiday_map().keys())
    cursor = ref + timedelta(days=1)
    while cursor.weekday() >= 5 or cursor in holidays:
        cursor += timedelta(days=1)
    return cursor


def detect_loosened_risk_limits(
    profile: RiskProfile,
    *,
    risk_per_trade_pct: Decimal,
    max_risk_per_trade_pct: Decimal,
    scalping_risk_pct: Decimal | None,
    intraday_risk_pct: Decimal | None,
    swing_risk_pct: Decimal | None,
    daily_loss_limit_pct: Decimal,
    weekly_loss_limit_pct: Decimal,
    max_simultaneous_positions: int,
    consecutive_loss_pause_count: int,
    max_open_exposure_pct: Decimal,
    max_bid_ask_spread_pct: Decimal,
    allow_naked_short: bool,
    allow_averaging_losers: bool,
) -> dict[str, Any]:
    """Identify risk-limit parameters being loosened so they can be deferred to next session."""
    loosened: dict[str, Any] = {}
    checks = [
        ("risk_per_trade_pct", risk_per_trade_pct > profile.risk_per_trade_pct, str(risk_per_trade_pct)),
        (
            "max_risk_per_trade_pct",
            max_risk_per_trade_pct > profile.max_risk_per_trade_pct,
            str(max_risk_per_trade_pct),
        ),
        (
            "scalping_risk_pct",
            scalping_risk_pct is not None and scalping_risk_pct > profile.scalping_risk_pct,
            str(scalping_risk_pct),
        ),
        (
            "intraday_risk_pct",
            intraday_risk_pct is not None and intraday_risk_pct > profile.intraday_risk_pct,
            str(intraday_risk_pct),
        ),
        (
            "swing_risk_pct",
            swing_risk_pct is not None and swing_risk_pct > profile.swing_risk_pct,
            str(swing_risk_pct),
        ),
        ("daily_loss_limit_pct", daily_loss_limit_pct > profile.daily_loss_limit_pct, str(daily_loss_limit_pct)),
        ("weekly_loss_limit_pct", weekly_loss_limit_pct > profile.weekly_loss_limit_pct, str(weekly_loss_limit_pct)),
        (
            "max_simultaneous_positions",
            max_simultaneous_positions > profile.max_simultaneous_positions,
            int(max_simultaneous_positions),
        ),
        (
            "consecutive_loss_pause_count",
            consecutive_loss_pause_count > profile.consecutive_loss_pause_count,
            int(consecutive_loss_pause_count),
        ),
        ("max_open_exposure_pct", max_open_exposure_pct > profile.max_open_exposure_pct, str(max_open_exposure_pct)),
        (
            "max_bid_ask_spread_pct",
            max_bid_ask_spread_pct > profile.max_bid_ask_spread_pct,
            str(max_bid_ask_spread_pct),
        ),
        ("allow_naked_short", (not profile.allow_naked_short) and allow_naked_short, bool(allow_naked_short)),
        (
            "allow_averaging_losers",
            (not profile.allow_averaging_losers) and allow_averaging_losers,
            bool(allow_averaging_losers),
        ),
    ]
    for key, is_looser, serialized in checks:
        if is_looser:
            loosened[key] = serialized
    return loosened


async def apply_due_risk_limit_updates(
    db: AsyncSession,
    profile: RiskProfile,
    *,
    today_ist: date | None = None,
) -> bool:
    """Activate queued next-session risk-limit loosenings once the effective session date arrives."""
    pending = profile.pending_risk_limits
    eff_date = profile.pending_limits_effective_date
    if not pending or eff_date is None:
        return False
    ref_day = today_ist or utc_now().astimezone(IST).date()
    if ref_day < eff_date:
        return False

    dec_fields = {
        "risk_per_trade_pct",
        "max_risk_per_trade_pct",
        "scalping_risk_pct",
        "intraday_risk_pct",
        "swing_risk_pct",
        "daily_loss_limit_pct",
        "weekly_loss_limit_pct",
        "max_open_exposure_pct",
        "max_bid_ask_spread_pct",
    }
    int_fields = {"max_simultaneous_positions", "consecutive_loss_pause_count"}
    bool_fields = {"allow_naked_short", "allow_averaging_losers"}

    applied_copy = dict(pending)
    for k, val in applied_copy.items():
        if k in dec_fields and val is not None:
            setattr(profile, k, Decimal(str(val)))
        elif k in int_fields and val is not None:
            setattr(profile, k, int(val))
        elif k in bool_fields and val is not None:
            setattr(profile, k, bool(val))

    profile.pending_risk_limits = None
    profile.pending_limits_effective_date = None
    db.add(
        RiskEvent(
            user_id=profile.user_id,
            event_type="PENDING_RISK_LIMITS_ACTIVATED",
            severity="INFO",
            message=f"Activated deferred next-session risk limits on {ref_day.isoformat()}",
            metadata_payload={"applied": applied_copy, "effective_date": eff_date.isoformat()},
            occurred_at=utc_now(),
        )
    )
    await record_audit_log(
        db,
        action="PENDING_RISK_LIMITS_ACTIVATED",
        resource_type="risk_profile",
        actor_user_id=profile.user_id,
        resource_id=str(profile.id),
        details={"applied": applied_copy, "effective_date": eff_date.isoformat()},
    )
    return True
