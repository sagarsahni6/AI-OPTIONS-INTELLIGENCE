from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter, BrokerOrderRequest, MarginLegRequest
from app.compliance.service import evaluate_live_compliance_gate
from app.core.config import TradingMode, get_settings
from app.core.exceptions import ConflictError, NotFoundError, SafetyViolationError
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.intel.service import is_event_risk_active
from app.journal.service import record_journal_entry
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.models.paper import PaperAccount, PaperPosition
from app.models.strategy import StrategyVersion
from app.models.trading import Position, TradeApproval, TradeProposal
from app.notifications.service import NotificationService, NotificationType
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile, list_open_symbols
from app.risk.portfolio_guard import get_correlation_matrix_safe
from app.risk.profit_gates import (
    apply_due_risk_limit_updates,
    assert_scalp_shadow_gate,
    classify_strategy_sleeve,
    compute_strategy_expectancy_stats,
    evaluate_short_vol_event_blackout,
    is_short_vol_strategy,
)
from app.risk.state import compute_live_risk_state, compute_stress_loss_per_lot
from app.strategies.promotion import assert_strategy_live_eligible
from app.strategies.registry import sync_strategy_catalog
from app.strategies.scaling_ladder import resolve_live_ladder_lot_cap

logger = get_logger(__name__)


def _round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    return ((price / tick).quantize(Decimal("1")) * tick).quantize(Decimal("0.01"))


def compute_proposal_binding_hash(
    *,
    proposal_id: uuid.UUID,
    underlying_name: str,
    trading_symbol: str,
    expiry_date: date,
    strike_price: Decimal,
    option_type: str,
    side: str,
    quantity: int,
    order_type: str,
    proposed_entry_price: Decimal,
    stop_loss_price: Decimal,
    target_price: Decimal,
    max_loss_inr: Decimal,
    strategy_version_id: uuid.UUID,
    legs_payload: list[dict[str, Any]] | None = None,
    product_type: str | None = None,
    holding_mode: str | None = None,
    trailing_sl_pct: Decimal | None = None,
    snapshot_subset: dict[str, Any] | None = None,
) -> str:
    canonical: dict[str, Any] = {
        "proposal_id": str(proposal_id),
        "underlying_name": underlying_name,
        "trading_symbol": trading_symbol,
        "expiry_date": expiry_date.isoformat(),
        "strike_price": str(strike_price.quantize(Decimal("0.01"))),
        "option_type": option_type,
        "side": side,
        "quantity": quantity,
        "order_type": order_type,
        "proposed_entry_price": str(proposed_entry_price.quantize(Decimal("0.01"))),
        "stop_loss_price": str(stop_loss_price.quantize(Decimal("0.01"))),
        "target_price": str(target_price.quantize(Decimal("0.01"))),
        "max_loss_inr": str(max_loss_inr.quantize(Decimal("0.01"))),
        "strategy_version_id": str(strategy_version_id),
        # M-02: bind every field the executor trades on.
        "product_type": product_type,
        "holding_mode": holding_mode,
        "trailing_sl_pct": (
            str(Decimal(str(trailing_sl_pct)).quantize(Decimal("0.01"))) if trailing_sl_pct is not None else None
        ),
        "snapshot": snapshot_subset or {},
    }
    if legs_payload:
        canonical["legs"] = [
            {
                "exchange": str(leg.get("exchange") or ""),
                "token": str(leg.get("token") or ""),
                "trading_symbol": str(leg["trading_symbol"]),
                "option_type": str(leg.get("option_type") or ""),
                "strike_price": str(leg.get("strike_price") or ""),
                "side": str(leg["side"]).upper(),
                "lot_size": int(leg.get("lot_size") or 0),
                "ratio": int(leg.get("ratio") or leg.get("lots") or 0),
                "quantity": int(leg["quantity"]),
                "price": str(Decimal(str(leg["price"])).quantize(Decimal("0.01"))),
            }
            for leg in legs_payload
        ]
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def execution_snapshot_subset(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Execution-relevant analysis-snapshot fields bound into the hash (M-02)."""
    snap = dict(snapshot or {})
    keys = (
        "strategy_code",
        "expected_value_inr",
        "iv_percentile",
        "iv_history_status",
        "enforce_0dte_cutoff",
        "enforce_phase4_caps",
        "is_explicit_event_structure",
        "source_basket_id",
        "adjustment_rule",
        "adjustment_fixed_lots",
    )
    return {k: (str(snap[k]) if snap.get(k) is not None else None) for k in keys}


class ProposalApprovalService:
    """Manages immutable TradeProposals, cryptographic approval binding, and expiries."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.notifier = NotificationService()

    async def create_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        trading_symbol: str,
        strategy_code: str = "LONG_CALL_MOMENTUM",
        side: str = "BUY",
        order_type: str = "LIMIT",
        stop_loss_price: Decimal | None = None,
        target_price: Decimal | None = None,
        ttl_seconds: int = 90,
        analysis_snapshot: dict[str, Any] | None = None,
        legs_override: list[dict[str, Any]] | None = None,
        fixed_lots: int | None = None,
        trailing_sl_pct: Decimal | None = None,
        holding_mode: str = "INTRADAY",
        product_type: str | None = None,
        trading_style: str = "INTRADAY",
    ) -> TradeProposal:
        settings = get_settings()
        normalized_order_type = order_type.strip().upper()
        if settings.trading_mode.value.startswith("LIVE") and normalized_order_type in {"MARKET", "STOPLOSS_MARKET"}:
            raise SafetyViolationError(
                f"Algo {normalized_order_type} orders are prohibited in LIVE mode; use marketable LIMIT orders.",
                code="ALGO_ORDER_TYPE_FORBIDDEN",
            )
        versions = await sync_strategy_catalog(db)
        ver: StrategyVersion | None = versions.get(strategy_code)
        if ver is None:
            ver = next(iter(versions.values()))
        ladder_cap: int | None = None
        if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
            await assert_strategy_live_eligible(db, strategy_code=strategy_code)
            ladder_cap = await resolve_live_ladder_lot_cap(
                db,
                strategy_code=strategy_code,
                user_id=user_id,
            )

        inst = await self.market_svc.get_instrument(db, trading_symbol)
        is_equity = inst.instrument_type == "EQ"
        if not (inst.is_eligible_fno or is_equity):
            raise SafetyViolationError("Proposal instrument must be eligible F&O or active cash equity")

        today_ist = utc_now().astimezone(IST).date()
        effective_expiry = inst.expiry_date or (today_ist + timedelta(days=30))
        effective_strike = inst.strike_price or Decimal("0.00")
        effective_option_type = inst.option_type or inst.instrument_type or "EQ"

        quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
        entry_px = (quote.ask_price if side == "BUY" else quote.bid_price) or quote.ltp
        sl_px = stop_loss_price or (
            (entry_px * Decimal("0.97")).quantize(Decimal("0.05"))
            if side == "BUY"
            else (entry_px * Decimal("1.03")).quantize(Decimal("0.05"))
        )
        tgt_px = target_price or (
            (entry_px * Decimal("1.10")).quantize(Decimal("0.05"))
            if side == "BUY"
            else max(Decimal("0.05"), (entry_px * Decimal("0.90")).quantize(Decimal("0.05")))
        )

        is_multi_leg = bool(legs_override and len(legs_override) > 1)
        profile = await get_or_create_risk_profile(db, user_id)
        normalized_holding = holding_mode.upper() if holding_mode.upper() in {"INTRADAY", "SWING"} else "INTRADAY"
        resolved_product = product_type or (
            "CARRYFORWARD"
            if normalized_holding == "SWING" and inst.exchange in {"NFO", "BFO"}
            else ("DELIVERY" if normalized_holding == "SWING" else "INTRADAY")
        )

        spot_cache: dict[str, Decimal] = {}

        async def _spot_for_underlying(underlying: str) -> Decimal | None:
            key = underlying.strip().upper()
            if key in spot_cache:
                return spot_cache[key]
            try:
                spot_inst = await self.market_svc.get_instrument(db, key)
                spot_q = await self.broker.get_quote(spot_inst.exchange, spot_inst.token, spot_inst.trading_symbol)
                if spot_q.ltp > Decimal("0"):
                    spot_cache[key] = spot_q.ltp
                    return spot_q.ltp
            except Exception as exc:
                logger.warning("proposal_spot_fetch_failed", underlying=key, error=str(exc))
                return None
            return None

        async def _require_spot_for_sell(underlying: str) -> Decimal:
            # M-10/M-34: SELL margin/stress inputs fail closed when the
            # underlying spot cannot be fetched — never strike-as-spot.
            spot = await _spot_for_underlying(underlying)
            if spot is None:
                raise SafetyViolationError(
                    f"Underlying spot unavailable for {underlying}; SELL margin/stress cannot be computed safely",
                    code="SPOT_UNAVAILABLE",
                )
            return spot

        per_lot_loss_internal: Decimal | None = None
        stress_loss_per_lot: Decimal | None = None
        resolved_legs: list[dict[str, Any]] = []
        multi_leg_max_profit: Decimal | None = None
        estimated_charges_per_lot = Decimal("50.00")
        if is_multi_leg and legs_override:
            payoff_specs: list[OptionLegSpec] = []
            margin_reqs: list[MarginLegRequest] = []
            for raw_leg in legs_override:
                leg_sym = str(raw_leg["trading_symbol"])
                leg_inst = await self.market_svc.get_instrument(db, leg_sym)
                if leg_inst.strike_price is None or leg_inst.option_type is None:
                    raise SafetyViolationError(f"Leg {leg_sym} must be an option contract")
                if leg_inst.underlying_name != inst.underlying_name or (
                    leg_inst.expiry_date is not None
                    and inst.expiry_date is not None
                    and leg_inst.expiry_date != inst.expiry_date
                ):
                    raise SafetyViolationError(
                        f"Leg {leg_sym} does not share underlying/expiry with the primary instrument",
                        code="LEG_UNDERLYING_EXPIRY_MISMATCH",
                    )
                leg_quote = await self.broker.get_quote(leg_inst.exchange, leg_inst.token, leg_inst.trading_symbol)
                leg_side = str(raw_leg["side"]).upper()
                if leg_side not in {"BUY", "SELL"}:
                    raise SafetyViolationError(f"Leg {leg_sym} has invalid side {leg_side}", code="LEG_SIDE_INVALID")
                leg_px = (leg_quote.ask_price if leg_side == "BUY" else leg_quote.bid_price) or leg_quote.ltp
                # H-18: client-supplied lot_size is ignored entirely;
                # payoff/margin/sizing always use the server lot size.
                leg_lot_size = int(leg_inst.lot_size)
                raw_ratio = raw_leg.get("ratio") or raw_leg.get("lots")
                if raw_ratio is None and raw_leg.get("quantity"):
                    raw_qty = int(raw_leg["quantity"])
                    if raw_qty <= 0 or raw_qty % leg_lot_size != 0:
                        raise SafetyViolationError(
                            f"Leg {leg_sym} quantity {raw_qty} is not a whole multiple of lot size {leg_lot_size}",
                            code="LEG_QUANTITY_INVALID",
                        )
                    raw_ratio = raw_qty // leg_lot_size
                leg_ratio = int(raw_ratio or 1)
                ratio_cap = 100 if fixed_lots is not None else 4
                if leg_ratio < 1 or leg_ratio > ratio_cap:
                    raise SafetyViolationError(
                        f"Leg {leg_sym} ratio {leg_ratio} outside allowed 1..{ratio_cap}",
                        code="LEG_RATIO_INVALID",
                    )
                leg_qty = leg_lot_size * leg_ratio
                resolved_legs.append(
                    {
                        "exchange": leg_inst.exchange,
                        "token": leg_inst.token,
                        "trading_symbol": leg_inst.trading_symbol,
                        "option_type": leg_inst.option_type,
                        "strike_price": str(leg_inst.strike_price),
                        "side": leg_side,
                        "lot_size": leg_inst.lot_size,
                        "ratio": leg_ratio,
                        "lots": leg_ratio,
                        "quantity": leg_qty,
                        "freeze_quantity": leg_inst.freeze_quantity,
                        "price": str(leg_px),
                    }
                )
                payoff_specs.append(
                    OptionLegSpec(
                        option_type=leg_inst.option_type,
                        side=leg_side,
                        strike=leg_inst.strike_price,
                        premium=leg_px,
                        quantity=leg_qty,
                    )
                )
                leg_spot = await _require_spot_for_sell(leg_inst.underlying_name) if leg_side == "SELL" else None
                margin_reqs.append(
                    MarginLegRequest(
                        exchange=leg_inst.exchange,
                        token=leg_inst.token,
                        trading_symbol=leg_inst.trading_symbol,
                        side=leg_side,
                        quantity=leg_qty,
                        price=leg_px,
                        product_type=resolved_product,
                        underlying_name=leg_inst.underlying_name,
                        option_type=leg_inst.option_type,
                        expiry_date=leg_inst.expiry_date,
                        strike_price=leg_inst.strike_price,
                        spot_price=leg_spot,
                    )
                )
            estimated_charges_per_lot = Decimal("50.00") * Decimal(len(resolved_legs))
            payoff = analyze_strategy_payoff(payoff_specs, estimated_charges_inr=estimated_charges_per_lot)
            margin_est = await self.broker.get_margin(margin_reqs)
            margin_per_lot = margin_est.total_margin_inr
            margin_is_est = margin_est.is_estimated
            defined_risk = payoff.is_defined_risk
            # Never substitute margin for undefined-risk max loss; use payoff max loss or stress loss
            per_lot_loss_internal = payoff.max_loss_inr if defined_risk else None
            if not defined_risk:
                spot_px = await _require_spot_for_sell(inst.underlying_name)
                stress_loss_per_lot = compute_stress_loss_per_lot(
                    legs=payoff_specs,
                    spot_price=spot_px,
                    estimated_charges_inr=estimated_charges_per_lot,
                )
            multi_leg_max_profit = payoff.max_profit_inr
            signed_net = sum(
                (
                    Decimal(leg["price"])
                    * Decimal(max(1, int(leg.get("ratio") or leg.get("lots") or 1)))
                    * (1 if leg["side"] == "BUY" else -1)
                    for leg in resolved_legs
                ),
                Decimal("0.00"),
            )
            net_entry = max(Decimal("0.05"), _round_to_tick(abs(signed_net)))
            entry_px = net_entry
            if stop_loss_price is None:
                if signed_net < Decimal("0"):
                    sl_px = _round_to_tick(net_entry * Decimal("1.80"))
                    tgt_px = target_price or max(Decimal("0.05"), _round_to_tick(net_entry * Decimal("0.30")))
                else:
                    sl_px = max(Decimal("0.05"), _round_to_tick(net_entry * Decimal("0.50")))
                    tgt_px = target_price or _round_to_tick(net_entry * Decimal("2.00"))
        else:
            margin_per_lot = (entry_px * Decimal(inst.lot_size)).quantize(Decimal("0.01"))
            margin_is_est = True
            try:
                single_spot = await _require_spot_for_sell(inst.underlying_name) if side == "SELL" else None
                margin_est = await self.broker.get_margin(
                    [
                        MarginLegRequest(
                            exchange=inst.exchange,
                            token=inst.token,
                            trading_symbol=inst.trading_symbol,
                            side=side,
                            quantity=inst.lot_size,
                            price=entry_px,
                            product_type=resolved_product,
                            underlying_name=inst.underlying_name,
                            option_type=inst.option_type,
                            expiry_date=inst.expiry_date,
                            strike_price=inst.strike_price,
                            spot_price=single_spot,
                        )
                    ]
                )
                if margin_est.total_margin_inr > Decimal("0"):
                    margin_per_lot = margin_est.total_margin_inr
                    margin_is_est = margin_est.is_estimated
            except SafetyViolationError:
                raise
            except Exception as exc:
                if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
                    raise SafetyViolationError(
                        f"Broker margin confirmation failed: {exc}", code="MARGIN_CONFIRMATION_FAILED"
                    ) from exc
                logger.warning("proposal_margin_estimate_failed", error=str(exc))
                margin_is_est = True
            try:
                charge_est = await self.broker.estimate_charges(
                    BrokerOrderRequest(
                        exchange=inst.exchange,
                        trading_symbol=inst.trading_symbol,
                        symbol_token=inst.token,
                        side=side,
                        order_type=order_type,
                        product_type=resolved_product,
                        quantity=inst.lot_size,
                        price=entry_px,
                        order_tag=f"{settings.angel_order_tag_prefix}_EST",
                        idempotency_key=f"est-{uuid.uuid4().hex[:12]}",
                    )
                )
                if charge_est.total_charges_inr > Decimal("0"):
                    estimated_charges_per_lot = charge_est.total_charges_inr
            except Exception as exc:
                if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
                    raise SafetyViolationError(
                        f"Broker charge estimate failed: {exc}", code="CHARGE_ESTIMATE_FAILED"
                    ) from exc
                logger.warning("proposal_charge_estimate_failed", error=str(exc))
            defined_risk = side == "BUY"
            if side == "SELL" and inst.strike_price is not None and inst.option_type in {"CE", "PE"}:
                spot_px = await _require_spot_for_sell(inst.underlying_name)
                stress_loss_per_lot = compute_stress_loss_per_lot(
                    legs=[
                        OptionLegSpec(
                            option_type=inst.option_type,
                            side="SELL",
                            strike=inst.strike_price,
                            premium=entry_px,
                            quantity=inst.lot_size,
                        )
                    ],
                    spot_price=spot_px,
                    estimated_charges_inr=estimated_charges_per_lot,
                )

        await apply_due_risk_limit_updates(db, profile, today_ist=today_ist)
        mode_key = "LIVE" if settings.trading_mode.value.startswith("LIVE") else "PAPER"
        open_baskets_count = await count_open_baskets(db, user_id=user_id, execution_mode=mode_key)
        open_symbols = await list_open_symbols(db, user_id=user_id, execution_mode=mode_key)
        risk_state = await compute_live_risk_state(
            db,
            broker=self.broker,
            user_id=user_id,
            execution_mode=settings.trading_mode.value,
            profile=profile,
        )
        if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
            compliance_ok, compliance_blockers, _ = await evaluate_live_compliance_gate(db, user_id, settings)
        else:
            compliance_ok = True
            compliance_blockers = []
        event_active, _ = await is_event_risk_active(db, underlying_name=inst.underlying_name)
        dq = await compute_symbol_data_quality(
            db,
            instrument=inst,
            symbol=inst.trading_symbol,
            quote=quote,
            max_stale_ms=settings.market_data_stale_ms,
            max_spread_pct=profile.max_bid_ask_spread_pct,
        )
        snap_in = dict(analysis_snapshot or {})
        # Adjustments transform an existing basket (H-11): risk must be
        # evaluated on the post-adjustment portfolio, so the source
        # basket's slot/symbols/remaining-loss are excluded rather than
        # double-counted against the adjustment legs.
        _src_basket = snap_in.get("source_basket_id")
        if _src_basket:
            _basket_symbols: set[str] = set()
            try:
                _basket_uuid = uuid.UUID(str(_src_basket))
            except ValueError:
                _basket_uuid = None
            _rows: list[Position | PaperPosition] = []
            if _basket_uuid is not None:
                if mode_key == "LIVE":
                    _rows = list(
                        (
                            await db.scalars(
                                select(Position).where(
                                    Position.user_id == user_id,
                                    Position.basket_id == _basket_uuid,
                                    Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED"]),
                                )
                            )
                        ).all()
                    )
                else:
                    _acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
                    _rows = (
                        list(
                            (
                                await db.scalars(
                                    select(PaperPosition).where(
                                        PaperPosition.paper_account_id == _acc.id,
                                        PaperPosition.basket_id == _basket_uuid,
                                        PaperPosition.status == "OPEN",
                                    )
                                )
                            ).all()
                        )
                        if _acc is not None
                        else []
                    )
                _basket_symbols = {r.trading_symbol for r in _rows}
            if _basket_symbols:
                open_symbols = [sym for sym in open_symbols if sym not in _basket_symbols]
                open_baskets_count = max(0, open_baskets_count - 1)
                _facts = snap_in.get("adjustment") or {}
                _before = _facts.get("max_loss_before_inr")
                if _before is not None:
                    risk_state.open_remaining_max_loss_inr = max(
                        Decimal("0.00"),
                        risk_state.open_remaining_max_loss_inr - Decimal(str(_before)),
                    )
                # The source basket's margin is released by the
                # adjustment; exclude its estimate from open exposure.
                with contextlib.suppress(Exception):
                    _src_margin = await self.broker.get_margin(
                        [
                            MarginLegRequest(
                                exchange=r.exchange,
                                trading_symbol=r.trading_symbol,
                                token=r.symbol_token,
                                side=str(r.side).upper(),
                                quantity=int(r.quantity),
                                price=Decimal(str(r.average_entry_price)),
                                product_type="INTRADAY",
                            )
                            for r in _rows
                        ]
                    )
                    risk_state.open_exposure_inr = max(
                        Decimal("0.00"),
                        risk_state.open_exposure_inr - _src_margin.total_margin_inr,
                    )
                risk_state.open_risk_items = [
                    item
                    for item in risk_state.open_risk_items
                    if str(item.get("basket_id") or "") != str(_src_basket)
                ]
                # Risk-size adjustments on the post-adjustment basket
                # max loss (H-11), not the standalone adjustment debit:
                # the roll's true remaining risk is the adjusted basket.
                _after_loss = _facts.get("max_loss_after_inr")
                if _after_loss is not None and fixed_lots:
                    _adj_per_lot = (Decimal(str(_after_loss)) / Decimal(fixed_lots)).quantize(Decimal("0.01"))
                    if _adj_per_lot > Decimal("0"):
                        per_lot_loss_internal = max(per_lot_loss_internal or Decimal("0.00"), _adj_per_lot)
                if str(snap_in.get("adjustment_rule") or "").upper() == "TWO_X_CREDIT_LOSS" and resolved_legs:
                    # A closing basket adds no new max loss; size it on
                    # the cash debit required to close (slippage risk),
                    # not the standalone payoff of the closing legs.
                    _close_debit = sum(
                        (
                            Decimal(str(leg["price"])) * Decimal(int(leg["quantity"]))
                            * (Decimal("1") if leg["side"] == "BUY" else Decimal("-1"))
                            for leg in resolved_legs
                        ),
                        Decimal("0.00"),
                    )
                    per_lot_loss_internal = max(Decimal("1.00"), _close_debit).quantize(Decimal("0.01"))
        eff_short_vol = is_short_vol_strategy(
            strategy_code=strategy_code,
            side=side,
            is_defined_risk=defined_risk,
        )
        eff_dte = max(0, (effective_expiry - today_ist).days)
        eff_sleeve = classify_strategy_sleeve(
            strategy_code=strategy_code,
            trading_style=trading_style,
            dte_days=eff_dte,
            is_short_vol=eff_short_vol,
        )
        sv_blackout, _ = await evaluate_short_vol_event_blackout(
            db,
            underlying_name=inst.underlying_name,
            is_short_vol=eff_short_vol,
            is_explicit_event_structure=bool(snap_in.get("is_explicit_event_structure", False)),
            blackout_days=settings.short_vol_event_blackout_days,
        )
        from app.intel.event_engine import evaluate_event_engine_decisions

        event_engine_dec = await evaluate_event_engine_decisions(
            db,
            underlying_name=inst.underlying_name,
            strategy_code=strategy_code,
            is_short_vol=eff_short_vol,
            is_explicit_event_structure=bool(snap_in.get("is_explicit_event_structure", False)),
            user_id=user_id,
            log_decisions=True,
        )
        corr_matrix = await get_correlation_matrix_safe(db, self.broker)
        measured_stats = await compute_strategy_expectancy_stats(
            db, strategy_code=strategy_code, user_id=user_id
        )
        raw_snap_ev = snap_in.get("expected_value_inr")
        is_live_mode = settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED
        # L-09/M-04: measured journal expectancy (>=10 samples) outranks
        # snapshot model EV; in LIVE, backtest-only EV cannot satisfy R16.
        if measured_stats.sample_count >= 10 and measured_stats.net_expectancy_inr is not None:
            resolved_ev_inr = measured_stats.net_expectancy_inr
        elif raw_snap_ev is not None:
            resolved_ev_inr = Decimal(str(raw_snap_ev))
        elif not is_live_mode and measured_stats.backtest_expectancy_inr is not None:
            resolved_ev_inr = measured_stats.backtest_expectancy_inr
        else:
            resolved_ev_inr = None
        raw_ivp = snap_in.get("iv_percentile")
        resolved_ivp = Decimal(str(raw_ivp)) if raw_ivp is not None else None

        # H-16: scalp/0DTE shadow gate on the live proposal path.
        if is_live_mode:
            await assert_scalp_shadow_gate(
                db,
                user_id=user_id,
                profile=profile,
                strategy_code=strategy_code,
                dte_days=eff_dte,
                equity_inr=risk_state.broker_equity_inr,
            )

        # M-07: candidate Greeks per lot for the R18 stress panel.
        cand_delta = cand_gamma = cand_vega = cand_theta = 0.0
        try:
            from app.greeks.bsm import compute_option_greeks

            greek_legs: list[tuple[Any, str, Decimal, int]] = []
            if is_multi_leg and resolved_legs:
                for leg in resolved_legs:
                    leg_inst_g = await self.market_svc.get_instrument(db, str(leg["trading_symbol"]))
                    greek_legs.append(
                        (
                            leg_inst_g,
                            str(leg["side"]),
                            Decimal(str(leg["price"])),
                            int(leg["lot_size"]) * int(leg["ratio"]),
                        )
                    )
            elif inst.strike_price is not None and inst.option_type in {"CE", "PE"}:
                greek_legs.append((inst, side, entry_px, inst.lot_size))
            for leg_inst_g, leg_side_g, leg_px_g, leg_qty_g in greek_legs:
                if leg_inst_g.strike_price is None or leg_inst_g.option_type not in {"CE", "PE"}:
                    continue
                spot_g = await _spot_for_underlying(leg_inst_g.underlying_name)
                if spot_g is None:
                    continue
                g = compute_option_greeks(
                    spot_price=spot_g,
                    strike_price=leg_inst_g.strike_price,
                    expiry_date=leg_inst_g.expiry_date or effective_expiry,
                    option_type=leg_inst_g.option_type,
                    market_price=leg_px_g,
                )
                sign = 1.0 if leg_side_g == "BUY" else -1.0
                cand_delta += float(g.delta) * sign * leg_qty_g
                cand_gamma += float(g.gamma) * sign * leg_qty_g
                cand_vega += float(g.vega_per_1pct) * sign * leg_qty_g
                cand_theta += float(g.theta_per_day) * sign * leg_qty_g
        except Exception as exc:
            logger.warning("candidate_greeks_failed", error=str(exc))
        measured_rr: float | None = None
        if (
            measured_stats.avg_win_inr is not None
            and measured_stats.avg_loss_inr is not None
            and measured_stats.avg_loss_inr > Decimal("0")
        ):
            measured_rr = float(measured_stats.avg_win_inr / measured_stats.avg_loss_inr)
        vix_raw = snap_in.get("vix_level", snap_in.get("vix"))
        vix_change_raw = snap_in.get("vix_change_pct")

        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode=settings.trading_mode.value,
                underlying_name=inst.underlying_name,
                trading_symbol=inst.trading_symbol,
                instrument_active=inst.is_active,
                is_eligible_fno=inst.is_eligible_fno,
                is_equity_cash=is_equity,
                trading_style=trading_style,
                expiry_date=effective_expiry,
                lot_size=inst.lot_size,
                freeze_quantity=inst.freeze_quantity,
                side=side,
                is_defined_risk=defined_risk,
                is_multi_leg=is_multi_leg,
                entry_price=entry_px,
                stop_loss_price=sl_px,
                target_price=tgt_px,
                bid_price=quote.bid_price,
                ask_price=quote.ask_price,
                live_ltp=quote.ltp,
                quote_ts_utc=quote.quote_ts_utc,
                quote_provenance=quote.provenance.value,
                available_funds_inr=risk_state.available_funds_inr,
                broker_equity_inr=risk_state.broker_equity_inr,
                required_margin_per_lot_inr=margin_per_lot,
                margin_is_estimated=margin_is_est,
                max_loss_per_lot_override_inr=per_lot_loss_internal,
                stress_loss_per_lot_inr=stress_loss_per_lot,
                estimated_charges_per_lot_inr=estimated_charges_per_lot,
                open_positions_count=open_baskets_count,
                open_exposure_inr=risk_state.open_exposure_inr,
                open_remaining_max_loss_inr=risk_state.open_remaining_max_loss_inr,
                open_symbols=open_symbols,
                today_realized_pnl_inr=risk_state.today_realized_pnl_inr,
                today_unrealized_pnl_inr=risk_state.today_unrealized_pnl_inr,
                weekly_realized_pnl_inr=risk_state.weekly_realized_pnl_inr,
                consecutive_losses=risk_state.consecutive_losses,
                daily_lockout=risk_state.daily_lockout,
                weekly_lockout=risk_state.weekly_lockout,
                broker_healthy=risk_state.broker_healthy,
                event_risk_active=(event_active or bool(event_engine_dec.get("hard_block"))),
                compliance_gate_passed=compliance_ok,
                data_quality_score=dq.overall_score,
                data_quality_issues=dq.issues,
                require_data_quality_score=True,
                strategy_code=strategy_code,
                strategy_sleeve=eff_sleeve,
                is_short_vol=eff_short_vol,
                short_vol_event_blackout=(sv_blackout or bool(event_engine_dec.get("short_vol_blackout"))),
                is_explicit_event_structure=bool(snap_in.get("is_explicit_event_structure", False)),
                iv_percentile=resolved_ivp,
                iv_history_status=str(snap_in.get("iv_history_status") or "") or None,
                require_iv_regime_gate=(
                    (eff_short_vol or resolved_ivp is not None) if is_live_mode else (resolved_ivp is not None)
                ),
                net_expectancy_per_lot_inr=resolved_ev_inr,
                require_net_expectancy_gate=True if is_live_mode else (resolved_ev_inr is not None),
                open_risk_items=risk_state.open_risk_items,
                portfolio_correlation_matrix=corr_matrix,
                portfolio_net_delta=risk_state.net_delta,
                portfolio_net_gamma=risk_state.net_gamma,
                portfolio_net_vega=risk_state.net_vega,
                portfolio_net_theta=risk_state.net_theta,
                portfolio_spot_ref_price=risk_state.spot_ref_price,
                require_portfolio_stress_gate=True,
                measured_win_rate_pct=(
                    float(measured_stats.win_rate * 100) if measured_stats.win_rate is not None else None
                ),
                measured_sample_count=measured_stats.sample_count,
                measured_reward_to_risk=measured_rr,
                vix_level=(float(Decimal(str(vix_raw))) if vix_raw is not None else None),
                vix_change_pct=(float(Decimal(str(vix_change_raw))) if vix_change_raw is not None else None),
                candidate_net_delta_per_lot=cand_delta,
                candidate_net_gamma_per_lot=cand_gamma,
                candidate_net_vega_per_lot=cand_vega,
                candidate_net_theta_per_lot=cand_theta,
                enforce_drawdown_ladder=True,
                enforce_0dte_cutoff=(
                    (eff_dte == 0)
                    if is_live_mode
                    else (eff_dte == 0 and bool(snap_in.get("enforce_0dte_cutoff", False)))
                ),
                enforce_phase4_caps=True if is_live_mode else bool(snap_in.get("enforce_phase4_caps", False)),
                ladder_max_lots=ladder_cap,
                fixed_lots=fixed_lots,
                live_safety_review_required=bool(getattr(profile, "live_safety_review_required", False)),
                live_safety_incident_reason=getattr(profile, "live_safety_incident_reason", None),
            ),
        )
        if not risk_out.passed:
            reasons: list[str] = []
            if "R15_BROKER_KILL_SWITCH_COMPLIANCE" in risk_out.failed_rules:
                if profile.kill_switch_active:
                    reasons.append("Kill switch is ACTIVE (deactivate on /risk)")
                if compliance_blockers:
                    reasons.extend(compliance_blockers)
            if "R09_MARGIN_CHECK" in risk_out.failed_rules:
                reasons.append("Broker margin confirmation failed or returned estimated in LIVE mode")
            if not reasons:
                for rule in risk_out.failed_rules:
                    detail = (risk_out.check_results.get(rule) or {}).get("detail")
                    if detail:
                        reasons.append(f"{rule}: {detail}")
            suffix = f" ({'; '.join(reasons)})" if reasons else ""
            raise SafetyViolationError(
                f"Cannot create proposal; risk checks failed: {', '.join(risk_out.failed_rules)}{suffix}",
                code="PROPOSAL_RISK_REJECTED",
                details={
                    "failed_rules": risk_out.failed_rules,
                    "kill_switch_active": bool(profile.kill_switch_active),
                    "compliance_blockers": compliance_blockers,
                    "event_engine": event_engine_dec,
                },
            )

        lots_count = max(1, risk_out.computed_lots or (risk_out.computed_quantity // max(1, inst.lot_size)))
        effective_qty = risk_out.computed_quantity
        effective_max_loss = risk_out.computed_max_loss_inr
        effective_margin = risk_out.computed_margin_inr
        if fixed_lots is not None:
            # Position-derived sizing (adjustments, H-11): the quantity
            # must match the open position, not fresh risk sizing. The
            # risk gates above passed at engine sizing; a fixed size
            # larger than the risk-approved size is refused outright.
            if fixed_lots > lots_count:
                raise SafetyViolationError(
                    f"Fixed lots {fixed_lots} exceed risk-approved lots {lots_count}; close instead of adjusting",
                    code="ADJUSTMENT_SIZE_EXCEEDS_RISK",
                )
            if fixed_lots < lots_count:
                scale = Decimal(fixed_lots) / Decimal(lots_count)
                effective_max_loss = (effective_max_loss * scale).quantize(Decimal("0.01"))
                effective_margin = (effective_margin * scale).quantize(Decimal("0.01"))
            lots_count = fixed_lots
            effective_qty = inst.lot_size * fixed_lots
            _adj_after = (snap_in.get("adjustment") or {}).get("max_loss_after_inr")
            if _adj_after is not None:
                effective_max_loss = max(effective_max_loss, Decimal(str(_adj_after)))
        if event_engine_dec.get("halve_size") and lots_count > 1:
            halved_lots = max(1, lots_count // 2)
            scale = Decimal(halved_lots) / Decimal(lots_count)
            lots_count = halved_lots
            effective_qty = inst.lot_size * lots_count
            effective_max_loss = (effective_max_loss * scale).quantize(Decimal("0.01"))
            effective_margin = (effective_margin * scale).quantize(Decimal("0.01"))
            event_engine_dec["applied_lots_after_halving"] = lots_count
        if is_multi_leg:
            for leg in resolved_legs:
                leg_ratio = max(1, int(leg.get("ratio") or leg.get("lots") or 1))
                leg["ratio"] = leg_ratio
                leg["lots"] = leg_ratio * lots_count
                leg["quantity"] = int(leg["lot_size"]) * leg_ratio * lots_count
                freeze_q = leg.get("freeze_quantity")
                if freeze_q and int(leg["quantity"]) > int(freeze_q):
                    raise SafetyViolationError(
                        f"Leg {leg['trading_symbol']} quantity {leg['quantity']} exceeds freeze quantity {freeze_q}",
                        code="LEG_FREEZE_QUANTITY_EXCEEDED",
                    )
        else:
            resolved_legs = [
                {
                    "exchange": inst.exchange,
                    "token": inst.token,
                    "trading_symbol": inst.trading_symbol,
                    "side": side,
                    "quantity": effective_qty,
                    "price": str(entry_px),
                }
            ]

        unit_loss_for_rr = per_lot_loss_internal or stress_loss_per_lot
        if is_multi_leg and multi_leg_max_profit is not None and unit_loss_for_rr and unit_loss_for_rr > Decimal("0"):
            rr = (multi_leg_max_profit / unit_loss_for_rr).quantize(Decimal("0.01"))
        else:
            rr = (
                ((tgt_px - entry_px) / (entry_px - sl_px)).quantize(Decimal("0.01"))
                if (side == "BUY" and entry_px > sl_px)
                else (
                    ((entry_px - tgt_px) / (sl_px - entry_px)).quantize(Decimal("0.01"))
                    if (side == "SELL" and sl_px > entry_px)
                    else Decimal("1.00")
                )
            )
        prop_id = uuid.uuid4()
        now = utc_now()
        final_snapshot: dict[str, Any] = {
            "strategy_code": strategy_code,
            **(analysis_snapshot or {}),
            "expected_value_inr": str(resolved_ev_inr) if resolved_ev_inr is not None else None,
            "event_engine": event_engine_dec,
        }
        binding_hash = compute_proposal_binding_hash(
            proposal_id=prop_id,
            underlying_name=inst.underlying_name,
            trading_symbol=inst.trading_symbol,
            expiry_date=effective_expiry,
            strike_price=effective_strike,
            option_type=effective_option_type,
            side=side,
            quantity=effective_qty,
            order_type=order_type,
            proposed_entry_price=entry_px,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            max_loss_inr=effective_max_loss,
            strategy_version_id=ver.id,
            legs_payload=resolved_legs,
            product_type=resolved_product,
            holding_mode=normalized_holding,
            trailing_sl_pct=trailing_sl_pct,
            snapshot_subset=execution_snapshot_subset(final_snapshot),
        )

        proposal = TradeProposal(
            id=prop_id,
            user_id=user_id,
            strategy_version_id=ver.id,
            execution_mode=settings.trading_mode.value,
            underlying_name=inst.underlying_name,
            trading_symbol=inst.trading_symbol,
            expiry_date=effective_expiry,
            strike_price=effective_strike,
            option_type=effective_option_type,
            side=side,
            quantity=effective_qty,
            order_type=order_type,
            proposed_entry_price=entry_px,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            max_loss_inr=effective_max_loss,
            estimated_margin_inr=effective_margin,
            margin_is_estimated=risk_out.margin_is_estimated,
            estimated_charges_inr=(estimated_charges_per_lot * Decimal(lots_count)).quantize(Decimal("0.01")),
            reward_to_risk=rr,
            legs_payload=resolved_legs,
            analysis_snapshot=final_snapshot,
            data_timestamp=quote.quote_ts_utc,
            expires_at=now + timedelta(seconds=ttl_seconds),
            binding_hash=binding_hash,
            status="PROPOSED",
            is_multi_leg=is_multi_leg,
            trailing_sl_pct=trailing_sl_pct,
            holding_mode=normalized_holding,
            product_type=resolved_product,
        )
        db.add(proposal)
        await db.flush()
        await self.notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.TRADE_APPROVAL_PENDING,
            severity="WARNING",
            title="Trade Proposal Awaiting Approval",
            message=f"{side} {risk_out.computed_quantity} {inst.trading_symbol} @ ₹{entry_px}",
            dedup_key=f"proposal-{proposal.id}",
            payload={
                "proposal_id": str(proposal.id),
                "instrument": inst.underlying_name,
                "trading_symbol": inst.trading_symbol,
                "strategy_code": strategy_code,
                "side": side,
                "quantity": risk_out.computed_quantity,
                "entry_price": str(entry_px),
                "stop_loss_price": str(sl_px) if sl_px is not None else None,
                "target_price": str(tgt_px) if tgt_px is not None else None,
                "expected_value_inr": str(resolved_ev_inr) if resolved_ev_inr is not None else None,
                "max_loss_inr": str(effective_max_loss),
                "estimated_margin_inr": str(effective_margin),
                "margin_is_estimated": bool(risk_out.margin_is_estimated),
                "estimated_charges_inr": str(proposal.estimated_charges_inr),
                "reward_to_risk": str(rr) if rr is not None else None,
                "legs": list(resolved_legs or []),
                "expires_at": proposal.expires_at.isoformat(),
            },
        )
        await record_audit_log(
            db,
            action="TRADE_PROPOSAL_CREATED",
            resource_type="trade_proposal",
            actor_user_id=user_id,
            resource_id=str(proposal.id),
            details={"symbol": inst.trading_symbol, "qty": risk_out.computed_quantity},
        )
        await db.commit()
        return proposal

    async def approve_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal_id: uuid.UUID,
        reason: str | None = None,
    ) -> TradeApproval:
        proposal = await db.scalar(
            select(TradeProposal).where(
                TradeProposal.id == proposal_id,
                TradeProposal.user_id == user_id,
            )
        )
        if proposal is None:
            raise NotFoundError("TradeProposal", str(proposal_id))
        if proposal.status != "PROPOSED":
            raise ConflictError(f"Proposal is already '{proposal.status}'", code="PROPOSAL_NOT_PENDING")

        now = utc_now()
        if proposal.expires_at.replace(tzinfo=now.tzinfo) <= now:
            proposal.status = "EXPIRED"
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.APPROVAL_EXPIRED,
                severity="WARNING",
                title="Trade Approval Expired",
                message=f"Proposal {proposal.trading_symbol} expired before confirmation.",
                dedup_key=f"exp-{proposal.id}",
            )
            await db.commit()
            raise SafetyViolationError("Trade proposal has expired", code="APPROVAL_EXPIRED")

        expected_hash = compute_proposal_binding_hash(
            proposal_id=proposal.id,
            underlying_name=proposal.underlying_name,
            trading_symbol=proposal.trading_symbol,
            expiry_date=proposal.expiry_date,
            strike_price=proposal.strike_price,
            option_type=proposal.option_type,
            side=proposal.side,
            quantity=proposal.quantity,
            order_type=proposal.order_type,
            proposed_entry_price=proposal.proposed_entry_price,
            stop_loss_price=proposal.stop_loss_price,
            target_price=proposal.target_price,
            max_loss_inr=proposal.max_loss_inr,
            strategy_version_id=proposal.strategy_version_id,
            legs_payload=proposal.legs_payload,
            product_type=proposal.product_type,
            holding_mode=proposal.holding_mode,
            trailing_sl_pct=proposal.trailing_sl_pct,
            snapshot_subset=execution_snapshot_subset(proposal.analysis_snapshot),
        )
        if expected_hash != proposal.binding_hash:
            proposal.status = "INVALIDATED"
            await db.commit()
            raise SafetyViolationError("Proposal material terms tampered; approval invalidated", code="HASH_MISMATCH")

        approval = TradeApproval(
            proposal_id=proposal.id,
            user_id=user_id,
            decision="APPROVED",
            bound_hash=expected_hash,
            decision_reason=reason or "Explicit user approval",
            approved_at=now,
            approval_expires_at=proposal.expires_at,
        )
        # L-01: CAS PROPOSED->APPROVED so concurrent approve/reject
        # resolves to ConflictError, not a unique-constraint 500.
        cas = await db.execute(
            update(TradeProposal)
            .where(TradeProposal.id == proposal.id, TradeProposal.status == "PROPOSED")
            .values(status="APPROVED")
        )
        if cast("CursorResult[Any]", cas).rowcount != 1:
            await db.rollback()
            raise ConflictError("Proposal was already decided", code="PROPOSAL_NOT_PENDING")
        proposal.status = "APPROVED"
        db.add(approval)
        await record_audit_log(
            db,
            action="TRADE_PROPOSAL_APPROVED",
            resource_type="trade_proposal",
            actor_user_id=user_id,
            resource_id=str(proposal.id),
            details={"bound_hash": expected_hash},
        )
        await db.commit()
        return approval

    async def reject_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal_id: uuid.UUID,
        reason: str = "User rejected proposal",
    ) -> TradeApproval:
        proposal = await db.scalar(
            select(TradeProposal).where(
                TradeProposal.id == proposal_id,
                TradeProposal.user_id == user_id,
            )
        )
        if proposal is None:
            raise NotFoundError("TradeProposal", str(proposal_id))
        if proposal.status != "PROPOSED":
            raise ConflictError(f"Proposal is already '{proposal.status}'")

        now = utc_now()
        approval = TradeApproval(
            proposal_id=proposal.id,
            user_id=user_id,
            decision="REJECTED",
            bound_hash=proposal.binding_hash,
            decision_reason=reason,
            approved_at=now,
            approval_expires_at=proposal.expires_at,
        )
        cas = await db.execute(
            update(TradeProposal)
            .where(TradeProposal.id == proposal.id, TradeProposal.status == "PROPOSED")
            .values(status="REJECTED")
        )
        if cast("CursorResult[Any]", cas).rowcount != 1:
            await db.rollback()
            raise ConflictError("Proposal was already decided", code="PROPOSAL_NOT_PENDING")
        proposal.status = "REJECTED"
        db.add(approval)
        await record_journal_entry(
            db,
            user_id=user_id,
            execution_mode="REJECTED",
            underlying_name=proposal.underlying_name,
            trading_symbol=proposal.trading_symbol,
            strategy_code=str(proposal.analysis_snapshot.get("strategy_code", "PROPOSAL")),
            market_regime="PROPOSAL_REVIEW",
            outcome_status="REJECTED",
            proposal_id=proposal.id,
            notes=reason,
        )
        await record_audit_log(
            db,
            action="TRADE_PROPOSAL_REJECTED",
            resource_type="trade_proposal",
            actor_user_id=user_id,
            resource_id=str(proposal.id),
            details={"reason": reason},
        )
        await db.commit()
        return approval
