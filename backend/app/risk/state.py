"""Live risk state aggregation and stress-loss computation from DB & broker state."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec
from app.brokers.base import CANONICAL_PENDING_ORDER_STATUSES, BrokerAdapter
from app.core.time_utils import IST, utc_now
from app.greeks.bsm import compute_option_greeks
from app.models.equity_delivery import DeliveryPosition
from app.models.market import Instrument
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.trading import BrokerOrder, Position, TradeProposal
from app.risk.profit_gates import classify_strategy_sleeve, is_short_vol_strategy


@dataclass(slots=True)
class LiveRiskState:
    broker_healthy: bool
    broker_equity_inr: Decimal
    available_funds_inr: Decimal
    open_exposure_inr: Decimal
    open_remaining_max_loss_inr: Decimal
    today_realized_pnl_inr: Decimal
    today_unrealized_pnl_inr: Decimal
    weekly_realized_pnl_inr: Decimal
    consecutive_losses: int
    daily_lockout: bool
    weekly_lockout: bool
    open_risk_items: list[dict[str, object]]
    net_delta: float
    net_gamma: float
    net_vega: float
    net_theta: float
    spot_ref_price: float


def _position_remaining_max_loss(
    *,
    side: str,
    quantity: int,
    current_price: Decimal,
    stop_loss_price: Decimal | None,
) -> Decimal:
    if quantity <= 0:
        return Decimal("0.00")
    qty = Decimal(quantity)
    cur = max(Decimal("0.00"), current_price)
    if side.upper() == "BUY":
        if stop_loss_price is None or stop_loss_price <= Decimal("0"):
            return (cur * qty).quantize(Decimal("0.01"))
        return (max(Decimal("0.00"), cur - stop_loss_price) * qty).quantize(Decimal("0.01"))
    # Short option/position
    if stop_loss_price is None or stop_loss_price <= Decimal("0"):
        return (cur * qty * Decimal("3.0")).quantize(Decimal("0.01"))
    if stop_loss_price > cur:
        return ((stop_loss_price - cur) * qty).quantize(Decimal("0.01"))
    return (cur * qty).quantize(Decimal("0.01"))


def compute_stress_loss_per_lot(
    *,
    legs: Sequence[OptionLegSpec],
    spot_price: Decimal,
    estimated_charges_inr: Decimal = Decimal("50.00"),
    shock_pcts: tuple[Decimal, ...] = (
        Decimal("-0.20"),
        Decimal("-0.15"),
        Decimal("-0.10"),
        Decimal("-0.05"),
        Decimal("0.00"),
        Decimal("0.05"),
        Decimal("0.10"),
        Decimal("0.15"),
        Decimal("0.20"),
    ),
) -> Decimal:
    """Compute theoretical worst-case stress loss across +-20% spot shocks (never substitutes margin)."""
    if not legs or spot_price <= Decimal("0"):
        return Decimal("0.00")

    net_premium_inr = Decimal("0.00")
    short_gamma_vega_buffer = Decimal("0.00")
    for leg in legs:
        qty = Decimal(leg.quantity)
        if leg.side.upper() == "BUY":
            net_premium_inr += leg.premium * qty
        else:
            net_premium_inr -= leg.premium * qty
            short_gamma_vega_buffer += max(Decimal("10.00"), leg.premium * Decimal("0.50")) * qty

    worst_loss = Decimal("0.00")
    for pct in shock_pcts:
        shocked_spot = max(Decimal("0.05"), spot_price * (Decimal("1.00") + pct))
        pnl = -net_premium_inr - estimated_charges_inr
        for leg in legs:
            intrinsic = (
                max(Decimal("0.00"), shocked_spot - leg.strike)
                if leg.option_type.upper() == "CE"
                else max(Decimal("0.00"), leg.strike - shocked_spot)
            )
            qty = Decimal(leg.quantity)
            if leg.side.upper() == "BUY":
                pnl += intrinsic * qty
            else:
                pnl -= intrinsic * qty
        if pct != Decimal("0.00"):
            pnl -= short_gamma_vega_buffer * Decimal("0.35")
        loss = max(Decimal("0.00"), -pnl)
        if loss > worst_loss:
            worst_loss = loss
    return worst_loss.quantize(Decimal("0.01"))


async def compute_live_risk_state(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    execution_mode: str,
    profile: RiskProfile,
    exclude_proposal_id: uuid.UUID | None = None,
    use_funds_cache: bool = False,
) -> LiveRiskState:
    """Aggregate broker equity, health, unrealized PnL, remaining max-loss exposure, and 7-day PnL."""
    mode_key = "LIVE" if execution_mode.startswith("LIVE") else "PAPER"
    today_ist = utc_now().astimezone(IST).date()
    week_start = today_ist - timedelta(days=6)

    week_snaps = (
        await db.scalars(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.execution_mode == mode_key,
                DailyRiskSnapshot.trading_date >= week_start,
                DailyRiskSnapshot.trading_date <= today_ist,
            )
        )
    ).all()
    today_snap = next((s for s in week_snaps if s.trading_date == today_ist), None)
    today_realized = today_snap.realized_pnl_inr if today_snap else Decimal("0.00")
    weekly_realized = sum((s.realized_pnl_inr for s in week_snaps), Decimal("0.00")).quantize(Decimal("0.01"))
    consecutive_losses = int(today_snap.consecutive_losses) if today_snap else 0
    daily_lockout = bool(today_snap.daily_lockout_triggered) if today_snap else False
    weekly_lockout = any(bool(s.weekly_lockout_triggered) for s in week_snaps)

    if mode_key == "LIVE":
        broker_healthy = True
        available_funds = Decimal("0.00")
        broker_equity = Decimal("0.00")
        utilized_margin = Decimal("0.00")
        try:
            from app.core.cache import shared_cache

            rms_cache_key = f"broker:rms:{user_id}"
            cached_rms = await shared_cache.get_json(rms_cache_key) if use_funds_cache else None
            if isinstance(cached_rms, dict) and "net_available_inr" in cached_rms:
                available_funds = max(Decimal("0.00"), Decimal(str(cached_rms["net_available_inr"])))
                utilized_margin = max(Decimal("0.00"), Decimal(str(cached_rms.get("utilized_margin_inr", "0.00"))))
            else:
                funds = await broker.get_funds()
                available_funds = max(Decimal("0.00"), funds.net_available_inr)
                utilized_margin = max(Decimal("0.00"), funds.utilized_margin_inr)
                if use_funds_cache:
                    await shared_cache.set_json(
                        rms_cache_key,
                        {
                            "net_available_inr": str(available_funds),
                            "utilized_margin_inr": str(utilized_margin),
                        },
                        ttl_seconds=20,
                    )
            broker_equity = max(Decimal("0.00"), (available_funds + utilized_margin).quantize(Decimal("0.01")))
        except Exception:
            broker_healthy = False

        open_live = (
            await db.scalars(
                select(Position).where(
                    Position.user_id == user_id,
                    Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED"]),
                )
            )
        ).all()
        live_del = (
            await db.scalars(
                select(DeliveryPosition).where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.mode == "LIVE",
                    DeliveryPosition.status.in_(["PENDING_FILL", "OPEN", "EXIT_PENDING"]),
                )
            )
        ).all()

        # Refresh unrealized MTM + realized cross-check from the broker
        # position book (M-16: external closes must not hide realized loss).
        broker_mtm_by_tok: dict[str, Decimal] = {}
        broker_realized_total: Decimal | None = None
        if broker_healthy:
            with contextlib.suppress(Exception):
                broker_positions = await broker.get_positions()
                broker_realized_total = sum(
                    (bp.realized_pnl_inr or Decimal("0.00") for bp in broker_positions), Decimal("0.00")
                ).quantize(Decimal("0.01"))
                for bp in broker_positions:
                    if bp.symbol_token:
                        broker_mtm_by_tok[bp.symbol_token] = bp.unrealized_pnl_inr

        unrealized = Decimal("0.00")
        rem_max_loss = Decimal("0.00")
        fallback_exposure = Decimal("0.00")
        for p in open_live:
            unrealized += broker_mtm_by_tok.get(p.symbol_token, p.unrealized_pnl_inr)
            rem_max_loss += _position_remaining_max_loss(
                side=p.side,
                quantity=p.quantity,
                current_price=p.current_price,
                stop_loss_price=p.stop_loss_price,
            )
            fallback_exposure += (p.average_entry_price * Decimal(p.quantity)).quantize(Decimal("0.01"))
        for dp in live_del:
            unrealized += dp.unrealized_pnl
            rem_max_loss += _position_remaining_max_loss(
                side="BUY",
                quantity=dp.qty,
                current_price=dp.current_price,
                stop_loss_price=dp.trailing_sl,
            )
            fallback_exposure += (dp.avg_price * Decimal(dp.qty)).quantize(Decimal("0.01"))

        # H-09: in-flight EXECUTING proposals / pending ENTRY orders
        # consume remaining-max-loss budget before fills reconcile.
        _pos_proposal_ids = {p.proposal_id for p in open_live if p.proposal_id is not None}
        _inflight_proposals = (
            await db.scalars(
                select(TradeProposal).where(
                    TradeProposal.user_id == user_id,
                    TradeProposal.status == "EXECUTING",
                )
            )
        ).all()
        _counted_inflight: set[uuid.UUID] = set()
        for _prop in _inflight_proposals:
            if exclude_proposal_id is not None and _prop.id == exclude_proposal_id:
                continue
            if _prop.id in _pos_proposal_ids or _prop.id in _counted_inflight:
                continue
            _counted_inflight.add(_prop.id)
            rem_max_loss += max(Decimal("0.00"), _prop.max_loss_inr or Decimal("0.00"))
            fallback_exposure += max(Decimal("0.00"), _prop.estimated_margin_inr or Decimal("0.00"))
        _inflight_orders = (
            await db.scalars(
                select(BrokerOrder).where(
                    BrokerOrder.user_id == user_id,
                    BrokerOrder.order_purpose == "ENTRY",
                    BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
                )
            )
        ).all()
        for _ord in _inflight_orders:
            if exclude_proposal_id is not None and _ord.proposal_id == exclude_proposal_id:
                continue
            if (
                _ord.proposal_id is None
                or _ord.proposal_id in _pos_proposal_ids
                or _ord.proposal_id in _counted_inflight
            ):
                continue
            _inflight_prop = await db.get(TradeProposal, _ord.proposal_id)
            if _inflight_prop is None:
                continue
            _counted_inflight.add(_inflight_prop.id)
            rem_max_loss += max(Decimal("0.00"), _inflight_prop.max_loss_inr or Decimal("0.00"))
            fallback_exposure += max(Decimal("0.00"), _inflight_prop.estimated_margin_inr or Decimal("0.00"))

        # M-17: Angel RMS `net` may exclude intraday MTM; never overstate
        # equity during a drawdown (add unrealized only when negative, so
        # gains are never double-counted if `net` already includes MTM).
        if broker_healthy:
            broker_equity = max(
                Decimal("0.00"),
                (available_funds + utilized_margin + min(Decimal("0.00"), unrealized)).quantize(Decimal("0.01")),
            )
        # M-16: trust the more negative of internal snapshot vs broker
        # position-book realized PnL (broker RMS liquidations / manual
        # square-offs outside the platform still count toward lockouts).
        if broker_realized_total is not None and broker_realized_total < today_realized:
            weekly_realized = (weekly_realized + (broker_realized_total - today_realized)).quantize(Decimal("0.01"))
            today_realized = broker_realized_total
            if broker_equity > Decimal("0"):
                _daily_limit = (broker_equity * profile.daily_loss_limit_pct / Decimal("100")).quantize(
                    Decimal("0.01")
                )
                if _daily_limit > Decimal("0") and today_realized <= -_daily_limit:
                    daily_lockout = True
                _weekly_limit = (broker_equity * profile.weekly_loss_limit_pct / Decimal("100")).quantize(
                    Decimal("0.01")
                )
                if _weekly_limit > Decimal("0") and weekly_realized <= -_weekly_limit:
                    weekly_lockout = True

        open_exposure = max(utilized_margin, fallback_exposure).quantize(Decimal("0.01"))
        # L-06: ratchet the drawdown-ladder peak (and halved latch) on
        # every live risk-state computation, not only at persistence
        # points, so intraday peaks are never forgotten.
        if broker_healthy and broker_equity > Decimal("0"):
            from app.risk.profit_gates import compute_drawdown_ladder_state

            dd = compute_drawdown_ladder_state(
                current_equity_inr=broker_equity,
                peak_equity_inr=profile.peak_equity_inr or Decimal("0.00"),
                peak_drawdown_halved=bool(profile.peak_drawdown_halved),
                daily_pnl_inr=today_realized + unrealized,
                weekly_pnl_inr=weekly_realized + unrealized,
            )
            new_peak = Decimal(str(dd["peak_equity_inr"]))
            new_halved = bool(dd["peak_drawdown_halved"])
            if new_peak != (profile.peak_equity_inr or Decimal("0.00")) or new_halved != bool(
                profile.peak_drawdown_halved
            ):
                profile.peak_equity_inr = new_peak
                profile.peak_drawdown_halved = new_halved
                await db.flush()
        _spot_map = await _fetch_spot_by_underlying(db, broker=broker, positions=open_live)
        open_items, n_d, n_g, n_v, n_t, s_ref = await _aggregate_open_greeks_and_risk_items(
            db,
            positions=open_live,
            delivery_positions=live_del,
            today_ist=today_ist,
            is_paper=False,
            spot_by_underlying=_spot_map,
        )
        return LiveRiskState(
            broker_healthy=broker_healthy,
            broker_equity_inr=broker_equity,
            available_funds_inr=available_funds.quantize(Decimal("0.01")),
            open_exposure_inr=open_exposure,
            open_remaining_max_loss_inr=rem_max_loss.quantize(Decimal("0.01")),
            today_realized_pnl_inr=today_realized.quantize(Decimal("0.01")),
            today_unrealized_pnl_inr=unrealized.quantize(Decimal("0.01")),
            weekly_realized_pnl_inr=weekly_realized,
            consecutive_losses=consecutive_losses,
            daily_lockout=daily_lockout,
            weekly_lockout=weekly_lockout,
            open_risk_items=open_items,
            net_delta=n_d,
            net_gamma=n_g,
            net_vega=n_v,
            net_theta=n_t,
            spot_ref_price=s_ref,
        )

    # PAPER mode: compute from PaperAccount + open PaperPosition/DeliveryPosition
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    paper_open = (
        (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == paper_acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        if paper_acc is not None
        else []
    )
    paper_del = (
        await db.scalars(
            select(DeliveryPosition).where(
                DeliveryPosition.user_id == user_id,
                DeliveryPosition.mode == "PAPER",
                DeliveryPosition.status == "OPEN",
            )
        )
    ).all()

    unrealized = Decimal("0.00")
    rem_max_loss = Decimal("0.00")
    basket_legs: dict[uuid.UUID, list[PaperPosition]] = {}
    for pp in paper_open:
        unrealized += pp.unrealized_pnl_inr
        if pp.basket_id is not None:
            basket_legs.setdefault(pp.basket_id, []).append(pp)
        else:
            rem_max_loss += _position_remaining_max_loss(
                side=pp.side,
                quantity=pp.quantity,
                current_price=pp.current_price,
                stop_loss_price=pp.stop_loss_price,
            )
    for legs in basket_legs.values():
        b_sl = next((leg.basket_stop_loss_inr for leg in legs if leg.basket_stop_loss_inr is not None), None)
        b_mtm = sum((leg.unrealized_pnl_inr for leg in legs), Decimal("0.00"))
        if b_sl is not None:
            if b_sl < Decimal("0"):
                rem_max_loss += max(Decimal("0.00"), min(-b_sl, b_mtm - b_sl))
            elif b_mtm >= b_sl:
                # Profit-lock SL at/above breakeven means worst remaining loss below zero is bounded at 0
                rem_max_loss += Decimal("0.00")
            else:
                rem_max_loss += max(Decimal("0.00"), -b_sl)
        else:
            for leg in legs:
                rem_max_loss += _position_remaining_max_loss(
                    side=leg.side,
                    quantity=leg.quantity,
                    current_price=leg.current_price,
                    stop_loss_price=leg.stop_loss_price,
                )
    for dp in paper_del:
        unrealized += dp.unrealized_pnl
        rem_max_loss += _position_remaining_max_loss(
            side="BUY",
            quantity=dp.qty,
            current_price=dp.current_price,
            stop_loss_price=dp.trailing_sl,
        )

    if paper_acc is not None:
        broker_equity = max(Decimal("0.00"), (paper_acc.cash_balance_inr + unrealized).quantize(Decimal("0.01")))
        available_funds = max(
            Decimal("0.00"), (paper_acc.cash_balance_inr - paper_acc.reserved_margin_inr).quantize(Decimal("0.01"))
        )
        open_exposure = max(Decimal("0.00"), paper_acc.reserved_margin_inr.quantize(Decimal("0.01")))
    else:
        broker_equity = max(Decimal("0.00"), profile.capital_inr.quantize(Decimal("0.01")))
        available_funds = broker_equity
        open_exposure = Decimal("0.00")

    _paper_spot_map = await _fetch_spot_by_underlying(db, broker=broker, positions=paper_open)
    open_items, n_d, n_g, n_v, n_t, s_ref = await _aggregate_open_greeks_and_risk_items(
        db,
        positions=paper_open,
        delivery_positions=paper_del,
        today_ist=today_ist,
        is_paper=True,
        spot_by_underlying=_paper_spot_map,
    )
    return LiveRiskState(
        broker_healthy=True,
        broker_equity_inr=broker_equity,
        available_funds_inr=available_funds,
        open_exposure_inr=open_exposure,
        open_remaining_max_loss_inr=rem_max_loss.quantize(Decimal("0.01")),
        today_realized_pnl_inr=today_realized.quantize(Decimal("0.01")),
        today_unrealized_pnl_inr=unrealized.quantize(Decimal("0.01")),
        weekly_realized_pnl_inr=weekly_realized,
        consecutive_losses=consecutive_losses,
        daily_lockout=daily_lockout,
        weekly_lockout=weekly_lockout,
        open_risk_items=open_items,
        net_delta=n_d,
        net_gamma=n_g,
        net_vega=n_v,
        net_theta=n_t,
        spot_ref_price=s_ref,
    )



async def _fetch_spot_by_underlying(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    positions: Sequence[PaperPosition | Position],
) -> dict[str, Decimal]:
    """Fetch underlying spot quotes for Greek computation (M-09)."""
    underlyings = {
        (getattr(p, "underlying_name", None) or "").strip().upper()
        for p in positions
        if getattr(p, "underlying_name", None)
    }
    spot_map: dict[str, Decimal] = {}
    for u in underlyings:
        if not u:
            continue
        with contextlib.suppress(Exception):
            inst = await db.scalar(select(Instrument).where(Instrument.trading_symbol == u))
            if inst is None:
                continue
            q = await broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
            if q.ltp > Decimal("0"):
                spot_map[u] = q.ltp
    return spot_map


async def _aggregate_open_greeks_and_risk_items(
    db: AsyncSession,
    *,
    positions: Sequence[PaperPosition | Position],
    delivery_positions: Sequence[DeliveryPosition],
    today_ist: object,
    is_paper: bool,
    spot_by_underlying: dict[str, Decimal] | None = None,
) -> tuple[list[dict[str, object]], float, float, float, float, float]:
    """Compute portfolio net delta/gamma/vega/theta and Phase 4 risk/sleeve heat items cleanly."""
    tokens = [p.symbol_token for p in positions if getattr(p, "symbol_token", None)]
    inst_by_tok: dict[str, Instrument] = {}
    if tokens:
        inst_rows = (await db.scalars(select(Instrument).where(Instrument.token.in_(tokens)))).all()
        inst_by_tok = {r.token: r for r in inst_rows}

    net_delta = 0.0
    net_gamma = 0.0
    net_vega = 0.0
    net_theta = 0.0
    spot_ref = 24500.0
    items: list[dict[str, object]] = []

    for p in positions:
        inst = inst_by_tok.get(p.symbol_token)
        qty = int(p.quantity)
        sign = 1.0 if p.side.upper() == "BUY" else -1.0
        exp_dt = getattr(p, "expiry_date", None) or (inst.expiry_date if inst else None)
        if inst is not None and inst.option_type in {"CE", "PE"} and inst.strike_price is not None and exp_dt:
            # M-09: Greeks must use the underlying spot, not strike-as-spot
            # (which treats every leg as ATM). Fall back to strike only
            # when no spot quote could be fetched.
            _u = (getattr(p, "underlying_name", None) or inst.underlying_name or "").strip().upper()
            est_spot = (spot_by_underlying or {}).get(_u) or inst.strike_price
            spot_ref = max(spot_ref, float(est_spot))
            with contextlib.suppress(Exception):
                g = compute_option_greeks(
                    spot_price=est_spot,
                    strike_price=inst.strike_price,
                    expiry_date=exp_dt,
                    option_type=inst.option_type,
                    market_price=max(Decimal("0.05"), p.current_price),
                )
                net_delta += float(g.delta) * sign * qty
                net_gamma += float(g.gamma) * sign * qty
                net_vega += float(g.vega_per_1pct) * sign * qty
                net_theta += float(g.theta_per_day) * sign * qty
        else:
            net_delta += sign * qty

        u_name = (
            getattr(p, "underlying_name", None)
            or (inst.underlying_name if inst else None)
            or p.trading_symbol[:6]
        ).upper()
        strat_code = (getattr(p, "strategy_code", None) or "UNKNOWN").upper()
        h_mode = (getattr(p, "holding_mode", None) or "INTRADAY").upper()
        dte_days = max(0, (exp_dt - today_ist).days) if exp_dt else None  # type: ignore[operator]
        short_v = is_short_vol_strategy(
            strategy_code=strat_code,
            side=p.side,
            is_defined_risk=(getattr(p, "basket_id", None) is not None or p.side.upper() == "BUY"),
        )
        sleeve = classify_strategy_sleeve(
            strategy_code=strat_code,
            trading_style=h_mode,
            dte_days=dte_days,
            is_short_vol=short_v,
        )
        leg_risk = _position_remaining_max_loss(
            side=p.side,
            quantity=qty,
            current_price=p.current_price,
            stop_loss_price=p.stop_loss_price,
        )
        b_sl = getattr(p, "basket_stop_loss_inr", None) if is_paper else None
        items.append(
            {
                "basket_id": str(p.basket_id) if getattr(p, "basket_id", None) else None,
                "underlying_name": u_name,
                "risk_inr": str(leg_risk),
                "explicit_basket_risk": str(abs(b_sl)) if b_sl is not None else None,
                "sleeve": sleeve,
                "is_short_vol": short_v,
                "is_zero_dte": bool(exp_dt is not None and exp_dt == today_ist),
            }
        )

    for dp in delivery_positions:
        net_delta += float(dp.qty)
        d_risk = _position_remaining_max_loss(
            side="BUY",
            quantity=dp.qty,
            current_price=dp.current_price,
            stop_loss_price=dp.trailing_sl,
        )
        items.append(
            {
                "basket_id": None,
                "underlying_name": dp.symbol.upper(),
                "risk_inr": str(d_risk),
                "explicit_basket_risk": None,
                "sleeve": "DIRECTIONAL",
                "is_short_vol": False,
                "is_zero_dte": False,
            }
        )

    return items, round(net_delta, 2), round(net_gamma, 4), round(net_vega, 2), round(net_theta, 2), spot_ref
