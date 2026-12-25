"""Phase 4 profit machinery: expectancy hurdles, 3-sleeve budgets, IV/event gates, heat, drawdown ladder & stress."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.backtesting.charges import (
    calculate_option_exercise_stt,
    calculate_option_trade_charges,
)
from app.core.config import TradingMode, get_settings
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
# C4/M8: proof samples must be independent evidence — distinct setups spread
# over distinct IST days, with a positive lower confidence bound.
SCALP_SHADOW_REQUIRED_DISTINCT_DAYS = 5
SCALP_SHADOW_REQUIRED_DISTINCT_SETUPS = 5
SCALP_SHADOW_LOOKBACK_DAYS = 90


@dataclass(frozen=True)
class ShadowLedgerExpectancyStats:
    """Counterfactual expectancy from settled shadow-ledger candidates.

    ``net_expectancy_per_lot_inr`` is repriced at 1 lot (H5): brokerage is
    flat per order, so dividing a multi-lot settlement by lots overstates
    the 1-lot expectancy a small account would actually earn.
    """

    strategy_code: str
    sample_count: int
    net_expectancy_per_lot_inr: Decimal | None
    avg_max_loss_per_lot_inr: Decimal | None = None
    distinct_days: int = 0
    distinct_setups: int = 0
    expectancy_ci_lower_per_lot_inr: Decimal | None = None
    excluded_no_reprice: int = 0

    @property
    def shadow_proven(self) -> bool:
        # Combined proof bar: independent evidence (C4: >=5 distinct days
        # and setups), statistical confidence (M8: 95% CI lower > 0), and
        # magnitude (H-17: expectancy >= 15% of per-lot max loss).
        if self.sample_count < SCALP_SHADOW_REQUIRED_SAMPLES or self.net_expectancy_per_lot_inr is None:
            return False
        if self.distinct_days < SCALP_SHADOW_REQUIRED_DISTINCT_DAYS:
            return False
        if self.distinct_setups < SCALP_SHADOW_REQUIRED_DISTINCT_SETUPS:
            return False
        if self.expectancy_ci_lower_per_lot_inr is None or self.expectancy_ci_lower_per_lot_inr <= Decimal("0"):
            return False
        if self.avg_max_loss_per_lot_inr is None or self.avg_max_loss_per_lot_inr <= Decimal("0"):
            return False
        hurdle = (self.avg_max_loss_per_lot_inr * get_settings().min_expectancy_to_max_loss_ratio).quantize(
            Decimal("0.01")
        )
        return self.net_expectancy_per_lot_inr >= hurdle


def _ledger_leg_signature(row: ShadowCandidate) -> tuple[tuple[str, str], ...]:
    legs = row.legs or []
    sig = sorted(
        (str(leg.get("trading_symbol") or "").upper(), str(leg.get("side") or "").upper())
        for leg in legs
        if isinstance(leg, dict)
    )
    return tuple(sig)


def _ledger_row_eligible(row: ShadowCandidate, *, user_id: Any | None = None) -> bool:
    """A settled ledger row counts as scalp-gate evidence only when the
    candidate would have traded absent the scalp gate (H-17).

    Requirements: taken or vetoed *only* by the scalp gate; non-veto
    quality gates passed (score >= 55, no entry-rule failures, regime /
    liquidity / reward-to-risk evidence when the strategy spec is known);
    recorded in a small-account capital context; and not belonging to a
    different user than the one asking for proof.
    """
    if user_id is not None and row.user_id is not None and row.user_id != user_id:
        return False
    threshold = get_settings().small_account_capital_threshold_inr
    if row.capital_inr is None or row.capital_inr >= threshold:
        return False
    if row.entry_rule_failures:
        return False
    if row.quality_score is None or row.quality_score < Decimal("55.00"):
        return False
    try:
        from app.strategies.registry import STRATEGY_BY_CODE

        spec = STRATEGY_BY_CODE.get((row.strategy_code or "").upper())
    except Exception:
        spec = None
    if spec is not None:
        if (row.market_regime or "").upper() not in {r.upper() for r in spec.eligible_regimes}:
            return False
        if row.reward_to_risk is None or row.reward_to_risk < spec.min_reward_to_risk:
            return False
        liq = (row.features or {}).get("min_leg_liquidity_score")
        if liq is not None:
            try:
                if Decimal(str(liq)) < spec.min_liquidity_score:
                    return False
            except Exception:
                return False
    if row.decision == "TAKEN":
        return True
    if row.decision != "VETOED":
        return False
    vetoes = {str(v) for v in (row.veto_reasons or [])}
    return bool(vetoes) and vetoes <= {SCALP_SHADOW_GATE_CODE}


MAX_LEDGER_SAMPLES_PER_DAY = 3


def _row_setup_signature(row: ShadowCandidate) -> str:
    """Setup signature for evidence dedupe (mirrors shadow.service C4)."""
    stored = (row.features or {}).get("setup_signature")
    if stored:
        return str(stored)
    import hashlib

    leg_parts = sorted(
        "|".join(
            [
                str(leg.get("trading_symbol") or "").upper(),
                str(leg.get("option_type") or "").upper(),
                str(leg.get("strike_price") or ""),
                str(leg.get("side") or "").upper(),
                str(leg.get("expiry_date") or "")[:10],
            ]
        )
        for leg in (row.legs or [])
        if isinstance(leg, dict)
    )
    entry_day = to_ist(row.entry_ts).date().isoformat() if row.entry_ts is not None else ""
    payload = "|".join(
        [
            (row.strategy_code or "").upper(),
            (row.underlying_name or "").upper(),
            entry_day,
            (row.decision or "").upper(),
            (row.direction or "").upper(),
            (row.holding_mode or "").upper(),
            ",".join(sorted(str(v) for v in (row.veto_reasons or []))),
            ";".join(leg_parts),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _reprice_net_per_lot_at_one_lot(row: ShadowCandidate) -> Decimal | None:
    """Net PnL per lot with charges repriced at exactly 1 lot (H5).

    Gross PnL scales linearly with lots (per-unit fills are identical), but
    brokerage (₹20/order + GST on it) does not: a 5-lot settlement divided
    by 5 understates 1-lot costs. Charges are recomputed leg-by-leg at
    1 lot from the recorded entry fills and exit marks. Returns None when
    the row lacks the legs/marks needed to reprice honestly.
    """
    legs = [leg for leg in (row.legs or []) if isinstance(leg, dict)]
    if not legs or row.gross_pnl_inr is None:
        return None
    marks = row.settlement_marks or {}
    try:
        lots = int(marks.get("lots_settled") or 0)
    except (TypeError, ValueError):
        lots = 0
    lots = lots if lots > 0 else max(1, int(row.suggested_lots or 1))
    entry_fills = marks.get("entry_fills") or {}
    charges_1lot = Decimal("0.00")
    for leg in legs:
        symbol = str(leg.get("trading_symbol") or "")
        side = str(leg.get("side") or "BUY").upper()
        lot_size = int(leg.get("lot_size") or 0)
        leg_lots = max(1, int(leg.get("lots") or 1))
        qty_1lot = lot_size * leg_lots
        if qty_1lot <= 0:
            return None
        entry_raw = entry_fills.get(symbol) if isinstance(entry_fills, dict) else None
        if entry_raw is None:
            entry_raw = leg.get("entry_price")
        if entry_raw is None:
            return None
        entry_px = Decimal(str(entry_raw))
        charges_1lot += calculate_option_trade_charges(
            side=side, price=entry_px, quantity=qty_1lot
        ).total_charges_inr
        exit_raw = marks.get(symbol)
        if exit_raw is None:
            return None
        exit_px = Decimal(str(exit_raw))
        if (row.exit_reason or "") == "EXPIRY_SETTLEMENT":
            if side == "BUY" and exit_px > Decimal("0"):
                charges_1lot += calculate_option_exercise_stt(
                    intrinsic_value=exit_px, quantity=qty_1lot
                )
        else:
            charges_1lot += calculate_option_trade_charges(
                side="SELL" if side == "BUY" else "BUY", price=exit_px, quantity=qty_1lot
            ).total_charges_inr
    gross_per_lot = row.gross_pnl_inr / Decimal(lots)
    return (gross_per_lot - charges_1lot).quantize(Decimal("0.01"))


def ledger_expectancy_from_rows(
    rows: list[ShadowCandidate],
    *,
    strategy_code: str,
    user_id: Any | None = None,
    now_utc: datetime | None = None,
    lookback_days: int = SCALP_SHADOW_LOOKBACK_DAYS,
) -> ShadowLedgerExpectancyStats:
    """Per-lot net expectancy over eligible settled ledger rows (pure).

    C4: rows are deduped by setup signature (earliest entry kept) so scan
    duplicates count once; H-17 additionally caps counted samples at
    ``MAX_LEDGER_SAMPLES_PER_DAY`` per IST day and scopes evidence to the
    requesting user. M8: when ``now_utc`` is given, the same evidence
    window as the gate decision applies (exit_ts within ``lookback_days``,
    latest 500). H5: each sample is repriced at 1 lot; rows that cannot be
    repriced are excluded and counted in ``excluded_no_reprice``.
    """
    eligible = [
        r
        for r in rows
        if r.status == "SETTLED" and r.net_pnl_inr is not None and _ledger_row_eligible(r, user_id=user_id)
    ]
    if now_utc is not None:
        cutoff = now_utc - timedelta(days=max(7, lookback_days))

        def _exit_key(r: ShadowCandidate) -> datetime:
            ts = r.exit_ts or r.settled_at or r.entry_ts
            if ts is not None and ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            return ts or cutoff

        eligible = [r for r in eligible if r.exit_ts is not None and _exit_key(r) >= cutoff]
        eligible.sort(key=_exit_key, reverse=True)
        eligible = eligible[:500]
    eligible.sort(key=lambda r: r.entry_ts or datetime.min.replace(tzinfo=UTC))
    per_lot: list[Decimal] = []
    max_losses: list[Decimal] = []
    seen_signatures: set[str] = set()
    per_day: dict[Any, int] = {}
    days: set[Any] = set()
    excluded_no_reprice = 0
    for row in eligible:
        signature = _row_setup_signature(row)
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)
        entry_day = to_ist(row.entry_ts).date() if row.entry_ts is not None else None
        if entry_day is not None and per_day.get(entry_day, 0) >= MAX_LEDGER_SAMPLES_PER_DAY:
            continue
        repriced = _reprice_net_per_lot_at_one_lot(row)
        if repriced is None:
            excluded_no_reprice += 1
            continue
        if entry_day is not None:
            per_day[entry_day] = per_day.get(entry_day, 0) + 1
            days.add(entry_day)
        per_lot.append(repriced)
        if row.max_loss_per_lot_inr is not None and row.max_loss_per_lot_inr > Decimal("0"):
            max_losses.append(row.max_loss_per_lot_inr)
    expectancy: Decimal | None = None
    ci_lower: Decimal | None = None
    if per_lot:
        n = Decimal(len(per_lot))
        mean = sum(per_lot, Decimal("0.00")) / n
        expectancy = mean.quantize(Decimal("0.01"))
        if len(per_lot) >= 2:
            variance = sum(((v - mean) ** 2 for v in per_lot), Decimal("0")) / (n - Decimal("1"))
            std_err = (variance / n).sqrt()
            ci_lower = (mean - Decimal("1.96") * std_err).quantize(Decimal("0.01"))
        else:
            ci_lower = expectancy
    avg_max_loss = (
        (sum(max_losses, Decimal("0.00")) / Decimal(len(max_losses))).quantize(Decimal("0.01"))
        if max_losses
        else None
    )
    return ShadowLedgerExpectancyStats(
        strategy_code=strategy_code.strip().upper(),
        sample_count=len(per_lot),
        net_expectancy_per_lot_inr=expectancy,
        avg_max_loss_per_lot_inr=avg_max_loss,
        distinct_days=len(days),
        distinct_setups=len(per_lot),
        expectancy_ci_lower_per_lot_inr=ci_lower,
        excluded_no_reprice=excluded_no_reprice,
    )


async def compute_shadow_ledger_expectancy_stats(
    db: AsyncSession,
    *,
    strategy_code: str,
    lookback_days: int = 90,
    user_id: Any | None = None,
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
    return ledger_expectancy_from_rows(
        rows, strategy_code=code, user_id=user_id, now_utc=utc_now(), lookback_days=lookback_days
    )


def is_small_account_profile(profile: RiskProfile | None) -> bool:
    return profile is not None and (getattr(profile, "profile_tier", "") or "").upper() == PROFILE_TIER_SMALL_ACCOUNT


SCALP_STRATEGY_CODES: frozenset[str] = frozenset(
    {
        "VWAP_BREAKOUT_SCALP",
        "ORB_GAMMA_SCALP",
        "GAMMA_SQUEEZE_MOMENTUM",
        "EXPIRY_GAMMA_BLAST",
        "EXPIRY_ZERO_DTE_DECAY",
    }
)


def is_scalp_or_0dte_strategy(strategy_code: str | None, *, dte_days: int | None = None) -> bool:
    code = (strategy_code or "").strip().upper()
    if dte_days is not None and dte_days <= 0:
        return True
    if code in SCALP_STRATEGY_CODES:
        return True
    try:
        from app.strategies.registry import STRATEGY_BY_CODE

        spec = STRATEGY_BY_CODE.get(code)
        if spec is not None and (spec.category or "").upper() == "SCALPING":
            return True
    except Exception:
        pass
    return False


async def assert_scalp_shadow_gate(
    db: AsyncSession,
    *,
    user_id: Any,
    profile: RiskProfile | None,
    strategy_code: str,
    dte_days: int | None,
    equity_inr: Decimal | None,
) -> None:
    """H-16: enforce the small-account scalp/0DTE shadow-proof gate on
    proposal creation and live execution, keyed on broker/paper equity
    or the SMALL_ACCOUNT tier — never self-declared capital."""
    from app.core.exceptions import SafetyViolationError

    if not is_scalp_or_0dte_strategy(strategy_code, dte_days=dte_days):
        return
    threshold = get_settings().small_account_capital_threshold_inr
    small = is_small_account_profile(profile) or (equity_inr is not None and equity_inr < threshold)
    if not small:
        return
    ledger_stats = await compute_shadow_ledger_expectancy_stats(db, strategy_code=strategy_code, user_id=user_id)
    if ledger_stats.shadow_proven:
        return
    journal_stats = await compute_strategy_expectancy_stats(db, strategy_code=strategy_code, user_id=user_id)
    journal_proven = (
        journal_stats.sample_count >= SCALP_SHADOW_REQUIRED_SAMPLES
        and journal_stats.net_expectancy_inr is not None
        and journal_stats.net_expectancy_inr > Decimal("0")
        and journal_stats.source in {"SHADOW_JOURNAL", "HYBRID"}
    )
    if journal_proven:
        return
    raise SafetyViolationError(
        f"Scalp/0DTE strategy {strategy_code} requires {SCALP_SHADOW_REQUIRED_SAMPLES} settled shadow samples "
        f"with expectancy >=15% of per-lot max loss on a small account "
        f"(have {ledger_stats.sample_count} eligible ledger samples)",
        code="SCALP_SHADOW_GATE",
    )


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


# --- Backtest-baseline qualification & normalization (C4 / H12) -------------
#
# A backtest may inform live expectancy only when it is evidence about the
# live policy on recorded data: non-synthetic provenance, an out-of-sample
# (walk-forward stitched) expectancy basis, and at least 30 OOS trades.
# Its expectancy is per backtest trade at backtest sizing, so it is
# normalized per lot — and scaled per unit of max loss when both sides'
# max-loss bases are known — before any comparison with per-lot live EV.
# Even then it may only haircut model EV (min(model, backtest)); with no
# journal sample it never replaces model EV.

MIN_OOS_TRADES_FOR_BASELINE = 30

_MODEL_GENERATED_SOURCES: frozenset[str] = frozenset(
    {
        "SYNTHETIC_BSM_REPLAY",
        "MODEL_GENERATED_FROM_UNDERLYING_CANDLES",
        "REAL_UNDERLYING_CANDLES",
        "MODEL_GENERATED",
    }
)


def backtest_baseline_qualification(
    *,
    is_synthetic: bool,
    data_source: str | None,
    total_trades: int,
    validation_config: dict[str, Any] | None = None,
) -> tuple[bool, str, int]:
    """Qualify a persisted backtest as a live-expectancy baseline.

    Returns (qualified, reason, oos_trades). Persisted ``BacktestMetric``
    rows carry OOS-stitched gate metrics by construction; when the run's
    validation_config records an expectancy basis it must be OOS_STITCHED
    (an in-sample headline disqualifies), and its recorded OOS trade count
    is authoritative over the metric row.
    """
    if is_synthetic:
        return False, "SYNTHETIC_DATASET", 0
    if (data_source or "").strip().upper() in _MODEL_GENERATED_SOURCES:
        return False, "MODEL_GENERATED_DATASET", 0
    vc = validation_config or {}
    basis = vc.get("expectancy_basis")
    if basis is not None and str(basis).upper() != "OOS_STITCHED":
        return False, f"NON_OOS_BASIS_{str(basis).upper()}", 0
    oos_trades = int(total_trades or 0)
    if vc.get("oos_trades") is not None:
        try:
            oos_trades = int(vc["oos_trades"])
        except (TypeError, ValueError):
            return False, "INVALID_OOS_TRADE_COUNT", 0
    if oos_trades < MIN_OOS_TRADES_FOR_BASELINE:
        return False, f"OOS_TRADES_{oos_trades}_UNDER_{MIN_OOS_TRADES_FOR_BASELINE}", oos_trades
    return True, "QUALIFIED_OOS_RECORDED", oos_trades


def normalize_backtest_expectancy(
    *,
    expectancy_per_trade_inr: Decimal,
    avg_lots_per_trade: Decimal | float | None = None,
    backtest_max_loss_per_lot_inr: Decimal | None = None,
    candidate_max_loss_per_lot_inr: Decimal | None = None,
) -> Decimal:
    """Normalize per-trade backtest expectancy to the candidate's per-lot basis.

    Per-lot: divide by the backtest's average lots per trade (1.0 only when
    the run recorded no sizing basis — legacy runs; new runs persist it).
    Per unit of max loss: when both max-loss bases are known, scale by
    candidate/backtest max loss so a backtest run at half the candidate's
    width does not understate the candidate-basis expectancy.
    """
    lots = Decimal(str(avg_lots_per_trade)) if avg_lots_per_trade else Decimal("1")
    if lots <= Decimal("0"):
        lots = Decimal("1")
    per_lot = expectancy_per_trade_inr / lots
    if (
        backtest_max_loss_per_lot_inr is not None
        and candidate_max_loss_per_lot_inr is not None
        and backtest_max_loss_per_lot_inr > Decimal("0")
        and candidate_max_loss_per_lot_inr > Decimal("0")
    ):
        per_lot = per_lot * (candidate_max_loss_per_lot_inr / backtest_max_loss_per_lot_inr)
    return per_lot.quantize(Decimal("0.01"))


def expectancy_per_unit_loss(expectancy_inr: float, avg_loss_inr: float | None) -> float | None:
    """Dimensionless expectancy per rupee of average loss (H12 divergence basis)."""
    if avg_loss_inr is None or avg_loss_inr <= 0:
        return None
    return expectancy_inr / avg_loss_inr


def expectancy_divergence_pct(
    *,
    shadow_expectancy_inr: float,
    shadow_avg_loss_inr: float | None,
    backtest_expectancy_inr: float,
    backtest_avg_loss_inr: float | None,
) -> float | None:
    """Divergence between shadow and backtest expectancy on a like-for-like basis.

    Inputs are per-lot expectancies. When both sides carry a loss basis
    (max loss per lot, or average loss per lot as its observable proxy),
    divergence compares expectancy per unit of that basis, so width/lot
    differences do not masquerade as strategy divergence. When a side
    has no loss basis (e.g. an all-win sample), divergence falls back to
    per-lot expectancy — still lot-normalized, never raw per-trade INR
    at mismatched sizing. Returns None only when the backtest expectancy
    is zero (no meaningful denominator).
    """
    shadow_ratio = expectancy_per_unit_loss(shadow_expectancy_inr, shadow_avg_loss_inr)
    bt_ratio = expectancy_per_unit_loss(backtest_expectancy_inr, backtest_avg_loss_inr)
    if shadow_ratio is not None and bt_ratio is not None and bt_ratio != 0:
        return round(abs(shadow_ratio - bt_ratio) / abs(bt_ratio) * 100.0, 2)
    if backtest_expectancy_inr == 0:
        return None
    return round(abs(shadow_expectancy_inr - backtest_expectancy_inr) / abs(backtest_expectancy_inr) * 100.0, 2)


@dataclass(slots=True)
class StrategyExpectancyStats:
    strategy_code: str
    source: str  # SHADOW_JOURNAL | RECORDED_BACKTEST_HAIRCUT_ONLY | HYBRID | NONE
    sample_count: int
    win_rate: Decimal | None
    avg_win_inr: Decimal | None
    avg_loss_inr: Decimal | None
    avg_charges_inr: Decimal
    avg_slippage_inr: Decimal
    # Per-trade INR expectancy (legacy unit: mixes lot sizes across trades).
    net_expectancy_inr: Decimal | None
    backtest_expectancy_inr: Decimal | None
    # H5: expectancy in R units (per-lot max-loss), the unit hurdles compare
    # against. Sourced from settled shadow-ledger TAKEN rows whose R is
    # normalized by max_loss_per_lot x lots at settlement time.
    expectancy_r: Decimal | None = None
    expectancy_r_sample_count: int = 0
    expectancy_r_source: str = "NONE"  # SHADOW_LEDGER_TAKEN_R | NONE
    # C4: backtest baseline qualification (recorded provenance, OOS basis,
    # >=30 OOS trades) behind backtest_expectancy_inr.
    backtest_oos_trades: int = 0
    backtest_qualification: str = "NO_BACKTEST"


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


def sleeve_capped_risk_pct(
    *,
    eff_risk_pct: Decimal,
    is_short_vol: bool,
    dte_days: int | None = None,
    asset_class: str | None = "OPTIONS",
    iv_allowed: bool = True,
    iv_size_multiplier: Decimal | None = None,
) -> Decimal:
    """Per-trade risk % after sleeve caps — the single sizing-budget formula.

    Premium/short-vol structures cap at ``premium_risk_per_trade_pct``, debit
    at ``debit_risk_per_trade_pct``, 0DTE options additionally at
    ``zero_dte_risk_budget_pct``, and an IV-regime size multiplier below 1.0
    scales the result (floored at 0.05%). Wing fitting, lot sizing and the
    Tier Feasibility preview must all use this so a structure fitted to the
    budget is also sized against the same budget.
    """
    settings = get_settings()
    sleeve_cap_pct = settings.premium_risk_per_trade_pct if is_short_vol else settings.debit_risk_per_trade_pct
    capped = min(eff_risk_pct, sleeve_cap_pct)
    if dte_days == 0 and (asset_class or "OPTIONS").upper() == "OPTIONS":
        capped = min(capped, settings.zero_dte_risk_budget_pct)
    if iv_allowed and iv_size_multiplier is not None and Decimal("0.00") < iv_size_multiplier < Decimal("1.00"):
        capped = max(Decimal("0.05"), (capped * iv_size_multiplier).quantize(Decimal("0.01")))
    return capped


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
    user_id: Any | None = None,
    candidate_max_loss_per_lot_inr: Decimal | None = None,
) -> StrategyExpectancyStats:
    """Compute post-cost expectancy from resolved shadow/live journal outcomes and recorded backtests.

    Backtest baselines must qualify (C4: recorded provenance, OOS basis,
    >=30 OOS trades) and are normalized per lot / per unit max loss. A
    qualified backtest with no journal sample is haircut-only evidence:
    ``net_expectancy_inr`` stays None and the normalized value is exposed
    as ``backtest_expectancy_inr`` for callers to apply as
    ``min(model_ev, backtest_ev)`` — it never replaces model EV outright.
    """
    code = strategy_code.strip().upper()
    cutoff = utc_now() - timedelta(days=max(7, lookback_days))
    journal_filters = [
        TradeJournal.strategy_code == code,
        TradeJournal.outcome_status != "REJECTED",
        TradeJournal.exit_ts.is_not(None),
        TradeJournal.exit_ts >= cutoff,
    ]
    if user_id is not None:
        journal_filters.append(TradeJournal.user_id == user_id)
    j_rows = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(*journal_filters)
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

    # Inspect recorded backtest runs for a qualified baseline (C4).
    bt_ev: Decimal | None = None
    bt_oos_trades = 0
    bt_qualification = "NO_BACKTEST"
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
    for run, param, metric in bt_rows:
        sp = param.strategy_params or {}
        if str(sp.get("strategy_code") or "").upper() != code:
            continue
        qualified, reason, oos_trades = backtest_baseline_qualification(
            is_synthetic=bool(run.is_synthetic),
            data_source=run.data_source,
            total_trades=int(metric.total_trades or 0),
            validation_config=param.validation_config or {},
        )
        bt_qualification = reason
        bt_oos_trades = oos_trades
        if not qualified:
            continue
        vc = param.validation_config or {}
        bt_max_loss = vc.get("avg_max_loss_per_lot_inr")
        bt_ev = normalize_backtest_expectancy(
            expectancy_per_trade_inr=Decimal(str(metric.expectancy_inr)),
            avg_lots_per_trade=vc.get("avg_lots_per_trade"),
            backtest_max_loss_per_lot_inr=Decimal(str(bt_max_loss)) if bt_max_loss else None,
            candidate_max_loss_per_lot_inr=candidate_max_loss_per_lot_inr,
        )
        break

    if n_trades >= 10 and j_ev is not None and bt_ev is not None:
        eff_ev = min(j_ev, bt_ev)
        source = "HYBRID"
    elif n_trades >= 10 and j_ev is not None:
        eff_ev = j_ev
        source = "SHADOW_JOURNAL"
    elif n_trades >= 1 and j_ev is not None:
        eff_ev = j_ev
        source = "SHADOW_JOURNAL"
    elif bt_ev is not None:
        # Haircut-only: no journal sample, so the backtest must not become
        # the expectancy. Callers apply min(model_ev, backtest_ev).
        eff_ev = None
        source = "RECORDED_BACKTEST_HAIRCUT_ONLY"
    else:
        eff_ev = None
        source = "NONE"

    # H5: R-unit expectancy from settled shadow-ledger TAKEN rows (deduped
    # by setup signature). Journal rows carry no per-trade max-loss, so R
    # cannot be derived from the journal alone; the ledger's R is already
    # normalized per lot of max loss.
    expectancy_r: Decimal | None = None
    expectancy_r_n = 0
    try:
        r_rows = list(
            (
                await db.scalars(
                    select(ShadowCandidate)
                    .where(
                        ShadowCandidate.strategy_code == code,
                        ShadowCandidate.status == "SETTLED",
                        ShadowCandidate.decision == "TAKEN",
                        ShadowCandidate.r_multiple.is_not(None),
                        ShadowCandidate.exit_ts.is_not(None),
                        ShadowCandidate.exit_ts >= cutoff,
                    )
                    .order_by(ShadowCandidate.entry_ts.asc())
                    .limit(1000)
                )
            ).all()
        )
        seen_sig: set[str] = set()
        r_values: list[Decimal] = []
        for r_row in r_rows:
            sig = _row_setup_signature(r_row)
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            r_values.append(Decimal(str(r_row.r_multiple)))
        if r_values:
            expectancy_r_n = len(r_values)
            expectancy_r = (sum(r_values, Decimal("0")) / Decimal(len(r_values))).quantize(
                Decimal("0.0001")
            )
    except Exception:
        expectancy_r = None
        expectancy_r_n = 0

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
        expectancy_r=expectancy_r,
        expectancy_r_sample_count=expectancy_r_n,
        expectancy_r_source="SHADOW_LEDGER_TAKEN_R" if expectancy_r is not None else "NONE",
        backtest_oos_trades=bt_oos_trades,
        backtest_qualification=bt_qualification,
    )


# Paper-only EV calibration (Option A, approved 2026-12-25): in PAPER mode
# with live execution disabled, the expectancy hurdle is EV > 0 after costs
# (ratio 0; the scorer's NEGATIVE_EXPECTED_VALUE veto and the auto-trader's
# require_ev_positive check enforce strict positivity). Rationale: at fair
# BSM premiums managed EV is negative after costs for every representative
# structure, and even with 15% rich/cheap mispricing most structures clear
# EV > 0 but not 5%/15% of max loss, so the live hurdle starves paper of
# the very evidence needed to judge the edge. Live keeps 15% (20% small).
PAPER_EV_HURDLE_RATIO = Decimal("0")
PAPER_EV_CALIBRATION_MODE = "PAPER_EV_POSITIVE"


def resolve_ev_hurdle_ratio(
    *,
    execution_mode: str | None = None,
    small_account: bool = False,
    settings: Any | None = None,
) -> tuple[Decimal, str]:
    """Mode-scoped EV hurdle. Paper calibration requires BOTH an explicit
    PAPER execution request from the caller AND runtime PAPER mode with
    live execution disabled; every other combination (live, approval,
    backtest, unknown/None) keeps the live 15%/20% hurdle, so the paper
    calibration cannot leak into a live path by omission."""
    s = settings if settings is not None else get_settings()
    if (
        str(execution_mode or "").strip().upper() == "PAPER"
        and s.trading_mode == TradingMode.PAPER
        and not s.live_execution_enabled
    ):
        return PAPER_EV_HURDLE_RATIO, PAPER_EV_CALIBRATION_MODE
    if small_account:
        return s.small_account_expectancy_ratio, "LIVE_SMALL_ACCOUNT"
    return s.min_expectancy_to_max_loss_ratio, "LIVE"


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


def evaluate_expectancy_hurdle_r(
    *,
    expectancy_r: Decimal | None,
    min_ratio: Decimal | None = None,
) -> tuple[bool, str]:
    """H5: expectancy hurdle in R units — EV >= ratio x max_loss ⟺ R >= ratio.

    Comparing per-trade INR expectancy (mixed lot sizes) against a per-lot
    hurdle inflates/deflates the ratio by historical position size; R units
    compare like with like.
    """
    ratio_req = min_ratio if min_ratio is not None else get_settings().min_expectancy_to_max_loss_ratio
    if expectancy_r is None:
        return False, f"MISSING_EXPECTANCY_R hurdle_r={ratio_req}"
    passed = expectancy_r >= ratio_req
    return passed, f"expectancy_r={expectancy_r}, hurdle_r={ratio_req} ({ratio_req * 100:.0f}% of max loss)"


def evaluate_cost_coverage_gate(
    *,
    round_trip_charges_inr: Decimal,
    slippage_estimate_inr: Decimal,
    target_profit_inr: Decimal | None,
    max_cost_ratio: Decimal | None = None,
    round_trip_slippage_inr: Decimal | None = None,
) -> tuple[bool, Decimal | None, str]:
    """Reject candidates whose friction eats too much of the target profit.

    Costs are the single round-trip figure shared with payoff/EV (H1):
    round-trip charges plus round-trip slippage. Prefer
    ``round_trip_slippage_inr`` (entry crossing + widened exit crossing);
    the legacy ``slippage_estimate_inr`` one-way input is doubled for
    callers that only know the entry half-spread. Fails when total costs
    exceed ``max_cost_ratio`` (default 15%) of the managed target profit.
    """
    ratio_cap = max_cost_ratio if max_cost_ratio is not None else get_settings().cost_coverage_max_ratio
    slip_rt = (
        round_trip_slippage_inr
        if round_trip_slippage_inr is not None
        else slippage_estimate_inr * Decimal("2")
    )
    total_cost = (round_trip_charges_inr + slip_rt).quantize(Decimal("0.01"))
    if target_profit_inr is None or target_profit_inr <= Decimal("0"):
        return False, None, f"COST_COVERAGE_TOO_LOW target_profit_unavailable costs={total_cost}"
    ratio = (total_cost / target_profit_inr).quantize(Decimal("0.0001"))
    passed = ratio <= ratio_cap
    detail = (
        f"COST_COVERAGE_TOO_LOW costs={total_cost} (charges={round_trip_charges_inr} "
        f"+ round_trip_slippage={slip_rt.quantize(Decimal('0.01'))}) target_profit={target_profit_inr} "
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
    """Gate on calibrated EV when a calibration model is available.

    ``win_inr``/``loss_inr`` are gross managed outcomes (target/stop before
    costs); the round-trip cost is subtracted exactly once here, and the
    hurdle denominator is the true max loss (C3/M11) — callers must not
    pass a loss figure that already embeds charges. Returns
    calibration_status UNAVAILABLE (and no veto) when the calibration
    module is absent or declines to score; the caller then applies the
    existing model-EV hurdle and records the unavailable status.

    M5: the calibrated probability is P(net R > 0) with the label already
    net of charges and slippage, so round-trip costs are NOT subtracted
    again here (``round_trip_cost_inr`` is accepted for call compatibility
    and reporting only). Remaining limitation: p is the probability of any
    net-positive managed exit, multiplied by the target/managed-risk
    payoffs — an approximation of E[PnL], not an exact expectation.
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
    # M5: p is net-of-cost (label R > 0 after charges+slippage); do not
    # subtract round_trip_cost_inr a second time.
    calibrated_ev = (p * win_inr - (Decimal("1") - p) * loss_inr).quantize(Decimal("0.01"))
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
    # Legacy per-trade INR units (mix lot sizes; kept for compatibility).
    cell_expectancy_inr: Decimal | None
    strategy_expectancy_inr: Decimal | None
    shrunk_expectancy_inr: Decimal | None
    trusted: bool
    source: str  # REGIME_SHRUNK | STRATEGY_LEVEL | NONE
    # H5: R-unit cell estimates from settled shadow-ledger TAKEN rows —
    # the units expectancy hurdles compare against.
    cell_expectancy_r: Decimal | None = None
    cell_r_sample_count: int = 0
    strategy_expectancy_r: Decimal | None = None
    shrunk_expectancy_r: Decimal | None = None
    r_trusted: bool = False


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

    # H5: R-unit regime cells from settled shadow-ledger TAKEN rows,
    # deduped by setup signature, shrunk toward the strategy-level R.
    cell_r: Decimal | None = None
    cell_r_n = 0
    strategy_r: Decimal | None = (
        strategy_stats.expectancy_r if strategy_stats is not None else None
    )
    shrunk_r: Decimal | None = strategy_r
    r_trusted = False
    try:
        r_rows = list(
            (
                await db.scalars(
                    select(ShadowCandidate)
                    .where(
                        ShadowCandidate.strategy_code == code,
                        ShadowCandidate.status == "SETTLED",
                        ShadowCandidate.decision == "TAKEN",
                        ShadowCandidate.r_multiple.is_not(None),
                        ShadowCandidate.exit_ts.is_not(None),
                        ShadowCandidate.exit_ts >= cutoff,
                    )
                    .order_by(ShadowCandidate.entry_ts.asc())
                    .limit(2000)
                )
            ).all()
        )
        seen_sig: set[str] = set()
        all_r: list[Decimal] = []
        cell_r_values: list[Decimal] = []
        for r_row in r_rows:
            sig = _row_setup_signature(r_row)
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            value = Decimal(str(r_row.r_multiple))
            all_r.append(value)
            if (r_row.market_regime or "").upper() == regime_key:
                cell_r_values.append(value)
        if strategy_r is None and all_r:
            strategy_r = (sum(all_r, Decimal("0")) / Decimal(len(all_r))).quantize(Decimal("0.0001"))
        cell_r_n = len(cell_r_values)
        if cell_r_values:
            cell_r = (sum(cell_r_values, Decimal("0")) / Decimal(cell_r_n)).quantize(Decimal("0.0001"))
        if cell_r is not None and cell_r_n >= min_n:
            r_trusted = True
            if strategy_r is not None:
                weight_r = Decimal(cell_r_n) / Decimal(cell_r_n + max(1, k))
                shrunk_r = (weight_r * cell_r + (Decimal("1") - weight_r) * strategy_r).quantize(
                    Decimal("0.0001")
                )
            else:
                shrunk_r = cell_r
        else:
            shrunk_r = strategy_r
    except Exception:
        cell_r = None
        cell_r_n = 0
        shrunk_r = strategy_r
        r_trusted = False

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
            cell_expectancy_r=cell_r,
            cell_r_sample_count=cell_r_n,
            strategy_expectancy_r=strategy_r,
            shrunk_expectancy_r=shrunk_r,
            r_trusted=r_trusted,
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
        cell_expectancy_r=cell_r,
        cell_r_sample_count=cell_r_n,
        strategy_expectancy_r=strategy_r,
        shrunk_expectancy_r=shrunk_r,
        r_trusted=r_trusted,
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
    capital_inr: Decimal | None = None,
    profile_tier: str | None = None,
) -> dict[str, Any]:
    """Identify risk-limit parameters being loosened so they can be deferred to next session."""
    loosened: dict[str, Any] = {}
    # M-06/H-16(a): capital raises and selectivity-removing tier
    # changes (SMALL_ACCOUNT -> STANDARD) are loosenings.
    if capital_inr is not None and capital_inr > profile.capital_inr:
        loosened["capital_inr"] = str(capital_inr)
    if (
        profile_tier is not None
        and (profile.profile_tier or "").upper() == PROFILE_TIER_SMALL_ACCOUNT
        and profile_tier.upper() == PROFILE_TIER_STANDARD
    ):
        loosened["profile_tier"] = PROFILE_TIER_STANDARD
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
        "capital_inr",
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
    old_capital = profile.capital_inr
    for k, val in applied_copy.items():
        if k in dec_fields and val is not None:
            setattr(profile, k, Decimal(str(val)))
        elif k in int_fields and val is not None:
            setattr(profile, k, int(val))
        elif k in bool_fields and val is not None:
            setattr(profile, k, bool(val))
        elif k == "profile_tier" and val is not None:
            profile.profile_tier = str(val).upper()
    if profile.capital_inr != old_capital:
        from app.models.paper import PaperAccount

        paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == profile.user_id))
        if paper_acc is not None:
            delta = (profile.capital_inr - old_capital).quantize(Decimal("0.01"))
            paper_acc.initial_capital_inr = profile.capital_inr
            paper_acc.cash_balance_inr = max(
                Decimal("0.00"), (paper_acc.cash_balance_inr + delta).quantize(Decimal("0.01"))
            )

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
