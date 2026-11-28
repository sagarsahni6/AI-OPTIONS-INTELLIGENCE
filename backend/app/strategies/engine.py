from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter, BrokerOrderRequest, MarginLegRequest
from app.core.time_utils import utc_now
from app.models.strategy import StrategyCandidate, StrategyEvaluation, StrategyVersion
from app.models.trading import TradeSignal
from app.strategies.base import GeneratedStrategyCandidate, StrategyLegBlueprint, StrategySpec
from app.strategies.registry import STRATEGY_CATALOG, sync_strategy_catalog
from app.strategies.scoring import score_strategy_candidate


class StrategyEngine:
    """Generates, prices, scores, and persists eligible defined-risk option strategies."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.analytics = AnalyticsService(broker)

    @staticmethod
    def _pick_strike_row(strikes: list[dict[str, Any]], offset: int) -> dict[str, Any] | None:
        atm_idx = next((idx for idx, row in enumerate(strikes) if row.get("is_atm")), None)
        if atm_idx is None:
            return None
        target = atm_idx + offset
        if 0 <= target < len(strikes):
            return strikes[target]
        return None

    @staticmethod
    def _build_leg(
        row: dict[str, Any],
        option_type: str,
        side: str,
        expiry_dt: date,
    ) -> StrategyLegBlueprint | None:
        leg = row.get(option_type)
        if not leg:
            return None
        ltp = Decimal(str(leg["ltp"]))
        bid = Decimal(str(leg["bid_price"])) if leg.get("bid_price") is not None else None
        ask = Decimal(str(leg["ask_price"])) if leg.get("ask_price") is not None else None
        entry_px = (ask if side == "BUY" and ask else bid if side == "SELL" and bid else ltp).quantize(Decimal("0.05"))
        if entry_px <= Decimal("0"):
            return None

        return StrategyLegBlueprint(
            token=str(leg["token"]),
            trading_symbol=str(leg["trading_symbol"]),
            option_type=option_type,
            side=side,
            strike_price=Decimal(str(row["strike_price"])),
            expiry_date=expiry_dt,
            lot_size=int(leg["lot_size"]),
            lots=1,
            entry_price=entry_px,
            bid_price=bid,
            ask_price=ask,
            liquidity_score=Decimal(str(leg.get("liquidity_score") or "50.0")),
            delta=Decimal(str(leg["delta"])) if leg.get("delta") is not None else None,
        )

    def _assemble_legs(
        self,
        spec: StrategySpec,
        strikes: list[dict[str, Any]],
        expiry_dt: date,
        regime_name: str,
    ) -> tuple[str, list[StrategyLegBlueprint]]:
        code = spec.strategy_code
        if code == "LONG_CALL_MOMENTUM":
            r = self._pick_strike_row(strikes, 0)
            leg = self._build_leg(r, "CE", "BUY", expiry_dt) if r else None
            return "BULLISH", [leg] if leg else []

        if code == "LONG_PUT_MOMENTUM":
            r = self._pick_strike_row(strikes, 0)
            leg = self._build_leg(r, "PE", "BUY", expiry_dt) if r else None
            return "BEARISH", [leg] if leg else []

        if code == "VWAP_BREAKOUT_SCALP":
            opt = "CE" if regime_name == "BULLISH_TREND" else "PE"
            direction = "BULLISH" if opt == "CE" else "BEARISH"
            r = self._pick_strike_row(strikes, 0)
            leg = self._build_leg(r, opt, "BUY", expiry_dt) if r else None
            return direction, [leg] if leg else []

        if code == "BULL_CALL_SPREAD":
            r_long = self._pick_strike_row(strikes, 0)
            r_short = self._pick_strike_row(strikes, 2)
            l1 = self._build_leg(r_long, "CE", "BUY", expiry_dt) if r_long else None
            l2 = self._build_leg(r_short, "CE", "SELL", expiry_dt) if r_short else None
            return "BULLISH", [l1, l2] if (l1 and l2) else []

        if code == "BEAR_PUT_SPREAD":
            r_long = self._pick_strike_row(strikes, 0)
            r_short = self._pick_strike_row(strikes, -2)
            l1 = self._build_leg(r_long, "PE", "BUY", expiry_dt) if r_long else None
            l2 = self._build_leg(r_short, "PE", "SELL", expiry_dt) if r_short else None
            return "BEARISH", [l1, l2] if (l1 and l2) else []

        if code == "BULL_PUT_SPREAD":
            r_short = self._pick_strike_row(strikes, -1)
            r_long = self._pick_strike_row(strikes, -3)
            l1 = self._build_leg(r_short, "PE", "SELL", expiry_dt) if r_short else None
            l2 = self._build_leg(r_long, "PE", "BUY", expiry_dt) if r_long else None
            return "BULLISH", [l1, l2] if (l1 and l2) else []

        if code == "BEAR_CALL_SPREAD":
            r_short = self._pick_strike_row(strikes, 1)
            r_long = self._pick_strike_row(strikes, 3)
            l1 = self._build_leg(r_short, "CE", "SELL", expiry_dt) if r_short else None
            l2 = self._build_leg(r_long, "CE", "BUY", expiry_dt) if r_long else None
            return "BEARISH", [l1, l2] if (l1 and l2) else []

        if code == "IRON_CONDOR":
            sp = self._pick_strike_row(strikes, -2)
            lp = self._pick_strike_row(strikes, -4)
            sc = self._pick_strike_row(strikes, 2)
            lc = self._pick_strike_row(strikes, 4)
            legs = [
                self._build_leg(sp, "PE", "SELL", expiry_dt) if sp else None,
                self._build_leg(lp, "PE", "BUY", expiry_dt) if lp else None,
                self._build_leg(sc, "CE", "SELL", expiry_dt) if sc else None,
                self._build_leg(lc, "CE", "BUY", expiry_dt) if lc else None,
            ]
            return "NEUTRAL", [x for x in legs if x is not None] if all(legs) else []

        if code == "IRON_BUTTERFLY":
            sp = self._pick_strike_row(strikes, 0)
            sc = self._pick_strike_row(strikes, 0)
            lp = self._pick_strike_row(strikes, -2)
            lc = self._pick_strike_row(strikes, 2)
            legs = [
                self._build_leg(sp, "PE", "SELL", expiry_dt) if sp else None,
                self._build_leg(sc, "CE", "SELL", expiry_dt) if sc else None,
                self._build_leg(lp, "PE", "BUY", expiry_dt) if lp else None,
                self._build_leg(lc, "CE", "BUY", expiry_dt) if lc else None,
            ]
            return "NEUTRAL", [x for x in legs if x is not None] if all(legs) else []

        return "NEUTRAL", []

    async def generate_candidates(
        self,
        db: AsyncSession,
        *,
        underlying: str = "NIFTY",
        timeframe: str = "5m",
    ) -> dict[str, Any]:
        versions_by_code = await sync_strategy_catalog(db)
        u_name = underlying.strip().upper()
        regime, _ = await self.analytics.get_market_regime(db, u_name, timeframe=timeframe)
        chain = await self.analytics.get_enriched_option_chain(db, u_name)
        vol = await self.analytics.get_volatility(db, u_name)

        strikes = chain.get("strikes") or []
        expiry_dt = date.fromisoformat(chain["expiry_date"])
        atm_iv = Decimal(vol["atm_iv_pct"]) if vol.get("atm_iv_pct") else None
        hv_20 = Decimal(vol["hv_20_pct"]) if vol.get("hv_20_pct") else None

        generated: list[GeneratedStrategyCandidate] = []
        persisted_records: list[dict[str, Any]] = []

        for spec in STRATEGY_CATALOG:
            if not spec.is_defined_risk:
                continue
            if regime.regime not in spec.eligible_regimes:
                continue

            direction, legs = self._assemble_legs(spec, strikes, expiry_dt, regime.regime)
            if not legs:
                continue

            # Estimate charges & margin per 1 lot
            first_leg = legs[0]
            charge_est = await self.broker.estimate_charges(
                BrokerOrderRequest(
                    exchange="NFO",
                    trading_symbol=first_leg.trading_symbol,
                    symbol_token=first_leg.token,
                    side=first_leg.side,
                    order_type="LIMIT",
                    quantity=first_leg.lot_size,
                    price=first_leg.entry_price,
                    order_tag="STRAT_EST",
                    idempotency_key=f"est-{spec.strategy_code}-{first_leg.token}",
                )
            )
            total_charges = charge_est.total_charges_inr * Decimal(len(legs))

            payoff_legs = [
                OptionLegSpec(
                    option_type=leg.option_type,
                    side=leg.side,
                    strike=leg.strike_price,
                    premium=leg.entry_price,
                    quantity=leg.lot_size,
                )
                for leg in legs
            ]
            payoff = analyze_strategy_payoff(payoff_legs, estimated_charges_inr=total_charges)
            if not payoff.is_defined_risk:
                continue

            margin_est = await self.broker.get_margin(
                [
                    MarginLegRequest(
                        token=leg.token,
                        trading_symbol=leg.trading_symbol,
                        side=leg.side,
                        quantity=leg.lot_size,
                        price=leg.entry_price,
                    )
                    for leg in legs
                ]
            )

            net_entry: Decimal = sum(
                ((leg.entry_price if leg.side == "BUY" else -leg.entry_price) for leg in legs),
                Decimal("0.00"),
            )
            max_profit_lot: Decimal | None
            if len(legs) == 1:
                sl_mult = Decimal("0.80") if spec.trading_style == "SCALPING" else Decimal("0.70")
                tgt_mult = Decimal("1.35") if spec.trading_style == "SCALPING" else Decimal("1.60")
                sl_px = (first_leg.entry_price * sl_mult).quantize(Decimal("0.05"))
                tgt_px = (first_leg.entry_price * tgt_mult).quantize(Decimal("0.05"))
                max_loss_lot = ((first_leg.entry_price - sl_px) * Decimal(first_leg.lot_size)) + total_charges
                max_profit_lot = ((tgt_px - first_leg.entry_price) * Decimal(first_leg.lot_size)) - total_charges
                rr = (max_profit_lot / max_loss_lot).quantize(Decimal("0.01")) if max_loss_lot > 0 else Decimal("0")
            else:
                sl_px = (abs(net_entry) * Decimal("0.55")).quantize(Decimal("0.05"))
                tgt_px = (abs(net_entry) * Decimal("1.60")).quantize(Decimal("0.05"))
                max_loss_lot = payoff.max_loss_inr or margin_est.total_margin_inr
                max_profit_lot = payoff.max_profit_inr
                rr = payoff.reward_to_risk or Decimal("0.50")

            score_res = score_strategy_candidate(
                spec=spec,
                market_regime=regime.regime,
                legs=legs,
                reward_to_risk=rr,
                atm_iv_pct=atm_iv,
                hv_20_pct=hv_20,
            )

            candidate_obj = GeneratedStrategyCandidate(
                strategy_code=spec.strategy_code,
                strategy_name=spec.name,
                strategy_version=spec.version,
                underlying_name=u_name,
                direction=direction,
                trading_style=spec.trading_style,
                legs=legs,
                proposed_entry_price=abs(net_entry).quantize(Decimal("0.05")),
                stop_loss_price=sl_px,
                target_price=tgt_px,
                max_loss_per_lot_inr=max_loss_lot.quantize(Decimal("0.01")),
                max_profit_per_lot_inr=max_profit_lot.quantize(Decimal("0.01")) if max_profit_lot else None,
                estimated_margin_per_lot_inr=margin_est.total_margin_inr,
                reward_to_risk=rr,
                breakevens=payoff.breakevens,
                quality_score=score_res.total_score,
                score_breakdown=score_res.breakdown,
                invalidation_rules=list(spec.invalidation_rules),
                status=score_res.status,
            )
            generated.append(candidate_obj)

            ver_row: StrategyVersion = versions_by_code[spec.strategy_code]
            db_cand = StrategyCandidate(
                strategy_version_id=ver_row.id,
                underlying_name=u_name,
                direction=direction,
                quality_score=score_res.total_score,
                status=score_res.status,
                legs_spec=[
                    {
                        "token": leg.token,
                        "trading_symbol": leg.trading_symbol,
                        "option_type": leg.option_type,
                        "side": leg.side,
                        "strike_price": str(leg.strike_price),
                        "expiry_date": leg.expiry_date.isoformat(),
                        "lot_size": leg.lot_size,
                        "entry_price": str(leg.entry_price),
                    }
                    for leg in legs
                ],
                score_breakdown={
                    **score_res.breakdown,
                    "max_loss_per_lot_inr": str(candidate_obj.max_loss_per_lot_inr),
                    "estimated_margin_per_lot_inr": str(candidate_obj.estimated_margin_per_lot_inr),
                    "reward_to_risk": str(rr),
                },
            )
            db.add(db_cand)
            await db.flush()

            db.add(
                StrategyEvaluation(
                    candidate_id=db_cand.id,
                    validation_status=score_res.status,
                    reward_to_risk=rr,
                    expected_value=(rr * Decimal("0.5") - Decimal("0.5")).quantize(Decimal("0.0001")),
                    evaluation_notes=score_res.breakdown,
                )
            )
            sig = TradeSignal(
                strategy_version_id=ver_row.id,
                candidate_id=db_cand.id,
                underlying_name=u_name,
                direction=direction,
                status="NEW" if score_res.status == "CANDIDATE" else "WAIT",
                quality_score=score_res.total_score,
                data_timestamp=utc_now(),
                signal_payload={
                    "strategy_code": spec.strategy_code,
                    "trading_style": spec.trading_style,
                    "proposed_entry_price": str(candidate_obj.proposed_entry_price),
                    "stop_loss_price": str(candidate_obj.stop_loss_price),
                    "target_price": str(candidate_obj.target_price),
                    "max_loss_per_lot_inr": str(candidate_obj.max_loss_per_lot_inr),
                    "estimated_margin_per_lot_inr": str(candidate_obj.estimated_margin_per_lot_inr),
                    "reward_to_risk": str(rr),
                    "legs": db_cand.legs_spec,
                    "invalidation_rules": candidate_obj.invalidation_rules,
                },
            )
            db.add(sig)
            await db.flush()

            persisted_records.append(
                {
                    "candidate_id": str(db_cand.id),
                    "signal_id": str(sig.id),
                    "strategy_code": spec.strategy_code,
                    "strategy_name": spec.name,
                    "strategy_version": spec.version,
                    "trading_style": spec.trading_style,
                    "underlying_name": u_name,
                    "direction": direction,
                    "quality_score": str(score_res.total_score),
                    "status": score_res.status,
                    "proposed_entry_price": str(candidate_obj.proposed_entry_price),
                    "stop_loss_price": str(candidate_obj.stop_loss_price),
                    "target_price": str(candidate_obj.target_price),
                    "max_loss_per_lot_inr": str(candidate_obj.max_loss_per_lot_inr),
                    "estimated_margin_per_lot_inr": str(candidate_obj.estimated_margin_per_lot_inr),
                    "reward_to_risk": str(rr),
                    "breakevens": [str(b) for b in candidate_obj.breakevens],
                    "legs": db_cand.legs_spec,
                    "score_breakdown": score_res.breakdown,
                    "invalidation_rules": candidate_obj.invalidation_rules,
                }
            )

        await db.commit()
        persisted_records.sort(key=lambda x: float(x["quality_score"]), reverse=True)
        return {
            "underlying_name": u_name,
            "market_regime": regime.regime,
            "bias": regime.bias,
            "decision": "CANDIDATES_FOUND" if any(c["status"] == "CANDIDATE" for c in persisted_records) else "WAIT",
            "candidates": persisted_records,
        }
