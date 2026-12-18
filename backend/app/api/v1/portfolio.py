from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.brokers.factory import get_broker_adapter
from app.core.config import TradingMode, get_settings
from app.core.time_utils import IST, utc_now
from app.database.session import get_db_session
from app.greeks.bsm import compute_option_greeks
from app.intel.market_pulse import get_market_pulse
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.models.paper import PaperAccount, PaperPosition
from app.models.trading import Position
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.portfolio_guard import get_correlation_matrix_safe, lookup_correlation
from app.risk.profit_gates import (
    classify_strategy_sleeve,
    compute_drawdown_ladder_state,
    compute_portfolio_heat_summary,
    evaluate_portfolio_stress_panel,
    is_short_vol_strategy,
)
from app.risk.state import compute_live_risk_state

router = APIRouter(prefix="/portfolio", tags=["Portfolio Risk & Greeks"])


@router.get("/heatmap")
async def get_portfolio_heatmap(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Aggregate live or paper portfolio Greeks, risk exposure at SL, underlying concentration, and stress scenarios."""
    settings = get_settings()
    # Capture the id before any DB work: later flushes/commits must never be able
    # to turn a plain attribute read into a lazy load on an expired instance.
    user_id = current_user.id
    is_paper = settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED
    mode = "PAPER" if is_paper else "LIVE"
    profile = await get_or_create_risk_profile(db, user_id)
    broker = get_broker_adapter()
    mkt = MarketDataService(broker)
    today_ist = utc_now().astimezone(IST).date()

    rows: list[Any]
    if is_paper:
        acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
        if acc is not None:
            rows = list(
                (
                    await db.scalars(
                        select(PaperPosition).where(
                            PaperPosition.paper_account_id == acc.id,
                            PaperPosition.status == "OPEN",
                        )
                    )
                ).all()
            )
            capital_inr = acc.initial_capital_inr
            reserved_margin = acc.reserved_margin_inr
        else:
            rows = []
            capital_inr = profile.capital_inr
            reserved_margin = Decimal("0.00")
    else:
        rows = list(
            (
                await db.scalars(
                    select(Position).where(
                        Position.user_id == user_id,
                        Position.status.in_(["OPEN", "EXIT_PENDING"]),
                    )
                )
            ).all()
        )
        capital_inr = profile.capital_inr
        reserved_margin = Decimal("0.00")

    net_delta = Decimal("0.00")
    net_gamma = Decimal("0.00")
    net_theta = Decimal("0.00")
    net_vega = Decimal("0.00")
    total_mtm = Decimal("0.00")
    total_risk_at_sl = Decimal("0.00")
    avg_spot_ref = Decimal("24500.00")
    spot_cache: dict[str, Decimal] = {}

    by_underlying: dict[str, dict[str, Any]] = {}
    by_holding: dict[str, dict[str, Any]] = {}
    positions_out: list[dict[str, Any]] = []

    # Detach loaded ORM objects before external quote calls so session commit/rollback cannot expire attributes.
    for pos in rows:
        db.expunge(pos)

    tokens = [pos.symbol_token for pos in rows if getattr(pos, "symbol_token", None)]
    inst_by_token: dict[str, Instrument] = {}
    if tokens:
        inst_rows = (
            await db.scalars(select(Instrument).where(Instrument.is_active.is_(True), Instrument.token.in_(tokens)))
        ).all()
        inst_by_token = {i.token: i for i in inst_rows}

    def _underlying_name(pos_row: Any, inst_row: Instrument | None) -> str:
        return (
            getattr(pos_row, "underlying_name", None)
            or (inst_row.underlying_name if inst_row else None)
            or pos_row.trading_symbol[:6]
        )

    spot_insts: dict[str, Instrument] = {}
    for pos in rows:
        inst = inst_by_token.get(pos.symbol_token)
        u_name = _underlying_name(pos, inst)
        if u_name not in spot_insts and u_name not in spot_cache:
            try:
                spot_inst = await mkt.get_instrument(db, u_name)
                spot_insts[u_name] = spot_inst
            except Exception:
                spot_cache[u_name] = Decimal("24500.00")

    if spot_insts:
        unique_spot_insts = list({(inst.exchange, inst.token): inst for inst in spot_insts.values()}.values())
        spot_quotes = await mkt._fetch_quotes_map(unique_spot_insts)
        for u_name, spot_inst in spot_insts.items():
            sq = spot_quotes.get((spot_inst.exchange, spot_inst.token))
            spot_cache[u_name] = sq.ltp if sq is not None and sq.ltp > Decimal("0") else Decimal("24500.00")

    paper_overlay = (
        await PaperTradingEngine(broker).get_open_positions_live_overlay(db, user_id, positions=rows)
        if is_paper and rows
        else {}
    )

    for pos in rows:
        inst = inst_by_token.get(pos.symbol_token)
        u_name = _underlying_name(pos, inst)
        spot = spot_cache.get(u_name, Decimal("24500.00"))
        avg_spot_ref = spot

        if is_paper and pos.id in paper_overlay:
            live_ltp, live_mtm = paper_overlay[pos.id]
            pos.current_price = live_ltp
            pos.unrealized_pnl_inr = live_mtm

        sign = Decimal("1") if pos.side.upper() == "BUY" else Decimal("-1")
        qty = Decimal(pos.quantity)
        delta_i = Decimal("0")
        gamma_i = Decimal("0")
        theta_i = Decimal("0")
        vega_i = Decimal("0")

        if inst is not None and inst.option_type in {"CE", "PE"} and inst.strike_price is not None:
            exp_dt: date = inst.expiry_date or getattr(pos, "expiry_date", None) or (today_ist + timedelta(days=3))
            g = compute_option_greeks(
                spot_price=spot,
                strike_price=inst.strike_price,
                expiry_date=exp_dt,
                option_type=inst.option_type,
                market_price=pos.current_price,
            )
            delta_i = (g.delta * sign * qty).quantize(Decimal("0.01"))
            gamma_i = (g.gamma * sign * qty).quantize(Decimal("0.0001"))
            theta_i = (g.theta_per_day * sign * qty).quantize(Decimal("0.01"))
            vega_i = (g.vega_per_1pct * sign * qty).quantize(Decimal("0.01"))
        else:
            delta_i = (sign * qty).quantize(Decimal("0.01"))

        sl_px = getattr(pos, "stop_loss_price", None)
        risk_inr = Decimal("0.00")
        if sl_px is not None and Decimal(sl_px) > Decimal("0"):
            risk_inr = (abs(pos.average_entry_price - Decimal(sl_px)) * qty).quantize(Decimal("0.01"))
        elif getattr(pos, "basket_stop_loss_inr", None) is not None:
            risk_inr = abs(Decimal(pos.basket_stop_loss_inr))

        pos_margin = getattr(pos, "reserved_margin_inr", Decimal("0.00"))
        if is_paper and pos_margin == Decimal("0.00"):
            pos_margin = (pos.average_entry_price * qty).quantize(Decimal("0.01"))
        if not is_paper:
            pos_margin = (pos.average_entry_price * qty).quantize(Decimal("0.01"))
            reserved_margin += pos_margin

        net_delta += delta_i
        net_gamma += gamma_i
        net_theta += theta_i
        net_vega += vega_i
        total_mtm += pos.unrealized_pnl_inr
        total_risk_at_sl += risk_inr

        u_bucket = by_underlying.setdefault(
            u_name,
            {
                "underlying_name": u_name,
                "positions": 0,
                "net_delta": Decimal("0.00"),
                "net_theta_per_day": Decimal("0.00"),
                "net_vega_per_1pct": Decimal("0.00"),
                "unrealized_pnl_inr": Decimal("0.00"),
                "risk_at_sl_inr": Decimal("0.00"),
            },
        )
        u_bucket["positions"] += 1
        u_bucket["net_delta"] += delta_i
        u_bucket["net_theta_per_day"] += theta_i
        u_bucket["net_vega_per_1pct"] += vega_i
        u_bucket["unrealized_pnl_inr"] += pos.unrealized_pnl_inr
        u_bucket["risk_at_sl_inr"] += risk_inr

        h_mode = getattr(pos, "holding_mode", "INTRADAY") or "INTRADAY"
        h_bucket = by_holding.setdefault(h_mode, {"holding_mode": h_mode, "count": 0, "mtm_inr": Decimal("0.00")})
        h_bucket["count"] += 1
        h_bucket["mtm_inr"] += pos.unrealized_pnl_inr

        positions_out.append(
            {
                "id": str(pos.id),
                "basket_id": str(pos.basket_id) if getattr(pos, "basket_id", None) else None,
                "underlying_name": u_name,
                "trading_symbol": pos.trading_symbol,
                "holding_mode": h_mode,
                "side": pos.side,
                "quantity": pos.quantity,
                "average_entry_price": str(pos.average_entry_price),
                "current_price": str(pos.current_price),
                "unrealized_pnl_inr": str(pos.unrealized_pnl_inr.quantize(Decimal("0.01"))),
                "risk_at_sl_inr": str(risk_inr),
                "delta": str(delta_i),
                "gamma": str(gamma_i),
                "theta_per_day": str(theta_i),
                "vega_per_1pct": str(vega_i),
            }
        )

    exposure_pct = (
        (reserved_margin / capital_inr * Decimal("100")).quantize(Decimal("0.01"))
        if capital_inr > Decimal("0")
        else Decimal("0.00")
    )

    stress_scenarios = []
    for move_pct in (-2.0, -1.0, 1.0, 2.0):
        d_s = float(avg_spot_ref) * (move_pct / 100.0)
        est_pnl = (float(net_delta) * d_s) + (0.5 * float(net_gamma) * (d_s**2))
        stress_scenarios.append(
            {
                "spot_shock_pct": move_pct,
                "estimated_pnl_inr": f"{est_pnl:.2f}",
            }
        )

    corr_matrix = await get_correlation_matrix_safe(db, broker)
    pulse = await get_market_pulse(db, broker)
    active_underlyings = list(by_underlying.keys())
    correlation_warnings: list[dict[str, Any]] = []
    for i, u1 in enumerate(active_underlyings):
        for u2 in active_underlyings[i + 1 :]:
            corr_val = lookup_correlation(corr_matrix, u1, u2)
            if corr_val >= 0.78:
                correlation_warnings.append(
                    {
                        "pair": f"{u1} / {u2}",
                        "correlation": corr_val,
                        "warning": f"High correlation (r={corr_val:.2f}) between open underlyings",
                    }
                )

    open_heat_items = [
        {
            "basket_id": str(pos.basket_id) if getattr(pos, "basket_id", None) else None,
            "underlying_name": _underlying_name(pos, inst_by_token.get(pos.symbol_token)).upper(),
            "risk_inr": str(
                (
                    abs(
                        pos.average_entry_price
                        - Decimal(getattr(pos, "stop_loss_price", None) or pos.average_entry_price)
                    )
                    * Decimal(pos.quantity)
                ).quantize(Decimal("0.01"))
                if getattr(pos, "stop_loss_price", None)
                else abs(Decimal(getattr(pos, "basket_stop_loss_inr", None) or "0.00"))
            ),
            "explicit_basket_risk": (
                str(abs(Decimal(pos.basket_stop_loss_inr)))
                if getattr(pos, "basket_stop_loss_inr", None) is not None
                else None
            ),
            "sleeve": classify_strategy_sleeve(
                strategy_code=getattr(pos, "strategy_code", None),
                trading_style=getattr(pos, "holding_mode", "INTRADAY"),
                dte_days=max(0, ((getattr(pos, "expiry_date", None) or today_ist) - today_ist).days)
                if getattr(pos, "expiry_date", None)
                else None,
            ),
            "is_short_vol": is_short_vol_strategy(
                strategy_code=getattr(pos, "strategy_code", None),
                side=pos.side,
                is_defined_risk=(getattr(pos, "basket_id", None) is not None or pos.side.upper() == "BUY"),
            ),
            "is_zero_dte": bool(getattr(pos, "expiry_date", None) == today_ist),
        }
        for pos in rows
    ]
    portfolio_heat = compute_portfolio_heat_summary(
        open_heat_items,
        broker_equity_inr=capital_inr,
        correlation_matrix=corr_matrix,
    )
    stress_panel = evaluate_portfolio_stress_panel(
        net_delta=float(net_delta),
        net_gamma=float(net_gamma),
        net_vega=float(net_vega),
        net_theta_per_day=float(net_theta),
        spot_ref_price=float(avg_spot_ref),
        open_risk_at_sl_inr=float(total_risk_at_sl),
        broker_equity_inr=capital_inr,
    )
    live_state = await compute_live_risk_state(
        db,
        broker=broker,
        user_id=user_id,
        execution_mode=settings.trading_mode.value,
        profile=profile,
    )
    drawdown_ladder = compute_drawdown_ladder_state(
        current_equity_inr=live_state.broker_equity_inr,
        peak_equity_inr=profile.peak_equity_inr,
        peak_drawdown_halved=profile.peak_drawdown_halved,
        daily_pnl_inr=live_state.today_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
        weekly_pnl_inr=live_state.weekly_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
    )

    await db.commit()
    return {
        "execution_mode": mode,
        "capital_inr": str(capital_inr.quantize(Decimal("0.01"))),
        "reserved_margin_inr": str(reserved_margin.quantize(Decimal("0.01"))),
        "exposure_utilization_pct": str(exposure_pct),
        "open_legs_count": len(rows),
        "total_unrealized_pnl_inr": str(total_mtm.quantize(Decimal("0.01"))),
        "total_risk_at_sl_inr": str(total_risk_at_sl.quantize(Decimal("0.01"))),
        "net_greeks": {
            "delta": str(net_delta.quantize(Decimal("0.01"))),
            "gamma": str(net_gamma.quantize(Decimal("0.0001"))),
            "theta_per_day": str(net_theta.quantize(Decimal("0.01"))),
            "vega_per_1pct": str(net_vega.quantize(Decimal("0.01"))),
        },
        "market_pulse": {
            "vix_level": pulse.get("vix_level"),
            "vix_change_pct": pulse.get("vix_change_pct"),
            "vix_regime": pulse.get("vix_regime"),
            "constituent_breadth_score": pulse.get("constituent_breadth_score"),
            "constituent_bias": pulse.get("constituent_bias"),
        },
        "correlation_warnings": correlation_warnings,
        "portfolio_heat": portfolio_heat,
        "stress_panel": stress_panel,
        "drawdown_ladder": {
            **drawdown_ladder,
            "size_multiplier": str(drawdown_ladder["size_multiplier"]),
            "peak_equity_inr": str(drawdown_ladder["peak_equity_inr"]),
            "peak_drawdown_pct": str(drawdown_ladder["peak_drawdown_pct"]),
            "daily_pnl_pct": str(drawdown_ladder["daily_pnl_pct"]),
            "weekly_pnl_pct": str(drawdown_ladder["weekly_pnl_pct"]),
        },
        "by_underlying": [
            {**{k: (str(v.quantize(Decimal("0.01"))) if isinstance(v, Decimal) else v) for k, v in item.items()}}
            for item in by_underlying.values()
        ],
        "by_holding_mode": [
            {
                "holding_mode": v["holding_mode"],
                "count": v["count"],
                "mtm_inr": str(v["mtm_inr"].quantize(Decimal("0.01"))),
            }
            for v in by_holding.values()
        ],
        "stress_scenarios": stress_scenarios,
        "positions": positions_out,
    }
