"""Stock F&O Momentum Scanner: reuses EquityDelivery research signals & routes strictly through RiskEngine."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter, MarginLegRequest
from app.compliance.service import evaluate_live_compliance_gate
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.equity_delivery.ensemble import DeliveryHorizon
from app.equity_delivery.scanner import EquityDeliveryScanner
from app.intel.event_engine import evaluate_event_engine_decisions
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.models.market import Instrument
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile, list_open_symbols
from app.risk.portfolio_guard import get_correlation_matrix_safe
from app.risk.profit_gates import (
    classify_strategy_sleeve,
    compute_strategy_expectancy_stats,
)
from app.risk.state import compute_live_risk_state


async def scan_stock_fno_momentum(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    user_id: uuid.UUID,
    symbols: list[str] | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Scan F&O stocks via EquityDelivery signals and route every option candidate through DeterministicRiskEngine."""
    settings = get_settings()
    watchlist = (
        [s.strip().upper() for s in symbols if s.strip()]
        if symbols
        else [s.strip().upper() for s in settings.stock_fno_watchlist_symbols.split(",") if s.strip()]
    )

    delivery_scanner = EquityDeliveryScanner()
    analytics = AnalyticsService(broker)
    await analytics.market_svc.sync_instruments(db)

    profile = await get_or_create_risk_profile(db, user_id)
    mode_key = "LIVE" if settings.trading_mode.value.startswith("LIVE") else "PAPER"
    risk_state = await compute_live_risk_state(
        db,
        broker=broker,
        user_id=user_id,
        execution_mode=settings.trading_mode.value,
        profile=profile,
    )
    open_baskets = await count_open_baskets(db, user_id=user_id, execution_mode=mode_key)
    open_syms = await list_open_symbols(db, user_id=user_id, execution_mode=mode_key)
    corr_matrix = await get_correlation_matrix_safe(db, broker)
    compliance_ok = (
        True
        if mode_key == "PAPER"
        else (await evaluate_live_compliance_gate(db, user_id, settings))[0]
    )

    # Filter watchlist strictly to stocks with active OPTSTK instruments in scrip master
    opt_stocks = set(
        (
            await db.scalars(
                select(Instrument.underlying_name)
                .where(
                    Instrument.is_active.is_(True),
                    Instrument.is_eligible_fno.is_(True),
                    Instrument.instrument_type == "OPTSTK",
                )
                .distinct()
            )
        ).all()
    )
    eligible_symbols = [sym for sym in watchlist if sym in opt_stocks][:limit]

    # Live equity signals only: direction must come from real delivery data,
    # never from an offline fallback. Symbols without a live signal are
    # skipped rather than assigned a fabricated direction.
    eq_signals = await delivery_scanner.scan_live(
        db,
        broker,
        horizon=DeliveryHorizon.SWING,
        custom_watchlist=eligible_symbols or watchlist[:4],
        min_score=40.0,
        limit=max(4, len(eligible_symbols)),
    )
    sig_by_sym = {res.score.symbol.upper(): res for res in eq_signals}

    candidates_out: list[dict[str, Any]] = []
    today_ist = utc_now().astimezone(IST).date()

    for sym in eligible_symbols:
        eq_sig = sig_by_sym.get(sym)
        if eq_sig is None:
            continue
        ai_score = float(eq_sig.score.ai_score)
        direction = "BULLISH" if ai_score >= 52.0 else "BEARISH"
        strat_code = "BULL_CALL_SPREAD" if direction == "BULLISH" else "BEAR_PUT_SPREAD"
        opt_type = "CE" if direction == "BULLISH" else "PE"

        try:
            chain = await analytics.get_enriched_option_chain(db, sym)
        except Exception as exc:
            get_logger(__name__).debug("stock_fno_chain_skipped", symbol=sym, error=str(exc))
            continue
        strikes = sorted(chain.get("strikes") or [], key=lambda r: Decimal(str(r["strike_price"])))
        if len(strikes) < 3:
            continue
        atm_k = Decimal(str(chain["atm_strike"]))
        mid_idx = min(range(len(strikes)), key=lambda i: abs(Decimal(str(strikes[i]["strike_price"])) - atm_k))

        buy_idx = mid_idx
        sell_idx = min(len(strikes) - 1, mid_idx + 1) if direction == "BULLISH" else max(0, mid_idx - 1)
        buy_cell = strikes[buy_idx].get(opt_type)
        sell_cell = strikes[sell_idx].get(opt_type) if sell_idx != buy_idx else None
        if not isinstance(buy_cell, dict):
            continue

        buy_inst = await analytics.market_svc.get_instrument(db, str(buy_cell["trading_symbol"]))
        buy_q = await broker.get_quote(buy_inst.exchange, buy_inst.token, buy_inst.trading_symbol)
        buy_px = (buy_q.ask_price or buy_q.ltp)

        payoff_specs = [
            OptionLegSpec(
                option_type=opt_type,
                side="BUY",
                strike=buy_inst.strike_price or atm_k,
                premium=buy_px,
                quantity=buy_inst.lot_size,
            )
        ]
        margin_legs = [
            MarginLegRequest(
                exchange=buy_inst.exchange,
                token=buy_inst.token,
                trading_symbol=buy_inst.trading_symbol,
                side="BUY",
                quantity=buy_inst.lot_size,
                price=buy_px,
                underlying_name=sym,
                option_type=opt_type,
                expiry_date=buy_inst.expiry_date,
                strike_price=buy_inst.strike_price,
            )
        ]
        if isinstance(sell_cell, dict) and str(sell_cell["trading_symbol"]) != buy_inst.trading_symbol:
            sell_inst = await analytics.market_svc.get_instrument(db, str(sell_cell["trading_symbol"]))
            sell_q = await broker.get_quote(sell_inst.exchange, sell_inst.token, sell_inst.trading_symbol)
            sell_px = (sell_q.bid_price or sell_q.ltp)
            payoff_specs.append(
                OptionLegSpec(
                    option_type=opt_type,
                    side="SELL",
                    strike=sell_inst.strike_price or atm_k,
                    premium=sell_px,
                    quantity=sell_inst.lot_size,
                )
            )
            margin_legs.append(
                MarginLegRequest(
                    exchange=sell_inst.exchange,
                    token=sell_inst.token,
                    trading_symbol=sell_inst.trading_symbol,
                    side="SELL",
                    quantity=sell_inst.lot_size,
                    price=sell_px,
                    underlying_name=sym,
                    option_type=opt_type,
                    expiry_date=sell_inst.expiry_date,
                    strike_price=sell_inst.strike_price,
                    spot_price=Decimal(str(chain["spot_price"])),
                )
            )
            is_multi = True
        else:
            strat_code = "LONG_CALL_MOMENTUM" if direction == "BULLISH" else "LONG_PUT_MOMENTUM"
            is_multi = False

        charges_est = Decimal("50.00") * Decimal(len(payoff_specs))
        payoff = analyze_strategy_payoff(payoff_specs, estimated_charges_inr=charges_est)
        margin_est = await broker.get_margin(margin_legs)
        net_entry = max(
            Decimal("0.50"),
            sum(
                (leg.premium * Decimal(1 if leg.side == "BUY" else -1) for leg in payoff_specs),
                Decimal("0.00"),
            ),
        )
        sl_px = max(Decimal("0.05"), (net_entry * Decimal("0.55")).quantize(Decimal("0.05")))
        tgt_px = (net_entry * Decimal("1.90")).quantize(Decimal("0.05"))
        raw_max_loss = payoff.max_loss_inr if payoff.max_loss_inr is not None else margin_est.total_margin_inr
        max_loss_1l = max(Decimal("1.00"), raw_max_loss)
        max_profit_1l = payoff.max_profit_inr or (max_loss_1l * Decimal("1.60"))
        rr = (max_profit_1l / max_loss_1l).quantize(Decimal("0.01"))
        exp_val_1l = ((Decimal("0.52") * max_profit_1l) - (Decimal("0.48") * max_loss_1l) - charges_est).quantize(
            Decimal("0.01")
        )

        ev_ctx = await evaluate_event_engine_decisions(
            db,
            underlying_name=sym,
            strategy_code=strat_code,
            is_short_vol=False,
            user_id=user_id,
            log_decisions=False,
        )
        dq = await compute_symbol_data_quality(
            db,
            instrument=buy_inst,
            symbol=buy_inst.trading_symbol,
            quote=buy_q,
            max_stale_ms=settings.market_data_stale_ms,
            max_spread_pct=profile.max_bid_ask_spread_pct,
        )
        measured = await compute_strategy_expectancy_stats(db, strategy_code=strat_code)

        # Mandatory routing through DeterministicRiskEngine (including R16 net expectancy & R17-R20!)
        exp_dt = buy_inst.expiry_date or (today_ist + timedelta(days=7))
        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode=settings.trading_mode.value,
                underlying_name=sym,
                trading_symbol=buy_inst.trading_symbol,
                instrument_active=buy_inst.is_active,
                is_eligible_fno=buy_inst.is_eligible_fno,
                trading_style="SWING",
                expiry_date=exp_dt,
                lot_size=buy_inst.lot_size,
                freeze_quantity=buy_inst.freeze_quantity,
                side="BUY",
                is_defined_risk=True,
                is_multi_leg=is_multi,
                entry_price=net_entry,
                stop_loss_price=sl_px,
                target_price=tgt_px,
                bid_price=buy_q.bid_price,
                ask_price=buy_q.ask_price,
                live_ltp=buy_q.ltp,
                quote_ts_utc=buy_q.quote_ts_utc,
                quote_provenance=buy_q.provenance.value,
                available_funds_inr=risk_state.available_funds_inr,
                broker_equity_inr=risk_state.broker_equity_inr,
                required_margin_per_lot_inr=margin_est.total_margin_inr,
                margin_is_estimated=margin_est.is_estimated,
                max_loss_per_lot_override_inr=max_loss_1l if is_multi else None,
                estimated_charges_per_lot_inr=charges_est,
                open_positions_count=open_baskets,
                open_exposure_inr=risk_state.open_exposure_inr,
                open_remaining_max_loss_inr=risk_state.open_remaining_max_loss_inr,
                open_symbols=open_syms,
                consecutive_losses=risk_state.consecutive_losses,
                daily_lockout=risk_state.daily_lockout,
                weekly_lockout=risk_state.weekly_lockout,
                broker_healthy=risk_state.broker_healthy,
                event_risk_active=bool(ev_ctx["hard_block"]),
                compliance_gate_passed=compliance_ok,
                data_quality_score=dq.overall_score,
                data_quality_issues=dq.issues,
                require_data_quality_score=True,
                strategy_code=strat_code,
                strategy_sleeve=classify_strategy_sleeve(strategy_code=strat_code, trading_style="SWING"),
                is_short_vol=False,
                net_expectancy_per_lot_inr=(
                    measured.net_expectancy_inr if measured.sample_count >= 10 else exp_val_1l
                ),
                require_net_expectancy_gate=True,
                open_risk_items=risk_state.open_risk_items,
                portfolio_correlation_matrix=corr_matrix,
                portfolio_net_delta=risk_state.net_delta,
                portfolio_net_gamma=risk_state.net_gamma,
                portfolio_net_vega=risk_state.net_vega,
                portfolio_net_theta=risk_state.net_theta,
                portfolio_spot_ref_price=risk_state.spot_ref_price,
                require_portfolio_stress_gate=True,
                enforce_phase4_caps=True,
                enforce_drawdown_ladder=True,
                live_safety_review_required=bool(profile.live_safety_review_required),
            ),
            max_stale_ms=max(settings.market_data_stale_ms, 20_000),
        )

        q_score = round(
            min(
                100.0,
                max(
                    0.0,
                    ai_score * 0.55
                    + min(25.0, float(rr) * 10.0)
                    + 18.0
                    - (6.0 if ev_ctx["halve_size"] else 0.0),
                ),
            ),
            2,
        )
        candidates_out.append(
            {
                "underlying_name": sym,
                "equity_momentum_score": round(ai_score, 2),
                "ai_equity_score": round(ai_score, 2),
                "direction": direction,
                "strategy_code": strat_code,
                "option_structure": "2_LEG_DEBIT_SPREAD" if is_multi else "SINGLE_LEG_DEBIT",
                "routed_through_risk_engine": True,
                "risk_passed": risk_out.passed,
                "failed_rules": risk_out.failed_rules,
                "risk_failed_rules": risk_out.failed_rules,
                "computed_lots": risk_out.computed_lots,
                "max_loss_inr": str(risk_out.computed_max_loss_inr),
                "computed_max_loss_inr": str(risk_out.computed_max_loss_inr),
                "estimated_margin_inr": str(risk_out.computed_margin_inr),
                "net_expectancy_per_lot_inr": str(exp_val_1l),
                "reward_to_risk": str(rr),
                "quality_score": str(q_score),
                "event_halved": bool(ev_ctx["halve_size"]),
                "event_context": ev_ctx,
                "legs": [
                    {
                        "trading_symbol": m.trading_symbol,
                        "side": m.side,
                        "option_type": m.option_type,
                        "strike_price": str(m.strike_price),
                        "quantity": m.quantity,
                        "price": str(m.price),
                    }
                    for m in margin_legs
                ],
            }
        )

    return {
        "module": "STOCK_FNO_MOMENTUM_GATED",
        "scanner": "STOCK_FNO_MOMENTUM_GATED",
        "profit_term": "FREQUENCY_AND_EDGE",
        "execution_mode": settings.trading_mode.value,
        "routed_through_risk_engine": True,
        "scanned_symbols": len(eligible_symbols),
        "candidates_count": len(candidates_out),
        "watchlist_checked": eligible_symbols,
        "count": len(candidates_out),
        "items": candidates_out,
        "candidates": candidates_out,
    }
