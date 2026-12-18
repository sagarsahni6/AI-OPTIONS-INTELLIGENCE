"""Corporate-action adjustments (splits, bonuses, dividends) for historical market candles."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerCandle
from app.core.time_utils import to_ist, utc_now
from app.models.market import CorporateAction, Instrument, MarketCandle


def apply_corporate_actions_to_bars(
    candles: Sequence[BrokerCandle],
    actions: Sequence[tuple[date, Decimal]],
) -> list[BrokerCandle]:
    """Return copy of BrokerCandles adjusted backwards for ex-date split/bonus/dividend factors."""
    if not actions or not candles:
        return list(candles)

    adjusted: list[BrokerCandle] = []
    for bar in candles:
        bar_date = to_ist(bar.candle_ts_utc).date()
        factor = Decimal("1.000000")
        for ex_dt, act_factor in actions:
            if bar_date < ex_dt and act_factor > Decimal("0"):
                factor *= act_factor
        if factor == Decimal("1"):
            adjusted.append(bar)
            continue
        inv = Decimal("1") / factor
        adjusted.append(
            bar.model_copy(
                update={
                    "open_price": max(Decimal("0.05"), (bar.open_price * factor).quantize(Decimal("0.05"))),
                    "high_price": max(Decimal("0.05"), (bar.high_price * factor).quantize(Decimal("0.05"))),
                    "low_price": max(Decimal("0.05"), (bar.low_price * factor).quantize(Decimal("0.05"))),
                    "close_price": max(Decimal("0.05"), (bar.close_price * factor).quantize(Decimal("0.05"))),
                    "volume": max(0, int(Decimal(bar.volume) * inv)),
                }
            )
        )
    return adjusted


async def upsert_corporate_action(
    db: AsyncSession,
    *,
    underlying_name: str,
    action_type: str,
    ex_date: date,
    ratio_numerator: Decimal,
    ratio_denominator: Decimal,
    adjustment_factor: Decimal | None = None,
    notes: str | None = None,
) -> CorporateAction:
    u_name = underlying_name.strip().upper()
    act_type = action_type.strip().upper()
    num = max(Decimal("0.000001"), Decimal(ratio_numerator))
    den = max(Decimal("0.000001"), Decimal(ratio_denominator))
    factor = (
        Decimal(adjustment_factor).quantize(Decimal("0.000001"))
        if adjustment_factor is not None
        else (den / num).quantize(Decimal("0.000001"))
    )

    row = await db.scalar(
        select(CorporateAction).where(
            CorporateAction.underlying_name == u_name,
            CorporateAction.ex_date == ex_date,
            CorporateAction.action_type == act_type,
        )
    )
    if row is None:
        row = CorporateAction(
            underlying_name=u_name,
            action_type=act_type,
            ex_date=ex_date,
            ratio_numerator=num,
            ratio_denominator=den,
            adjustment_factor=factor,
            applied=False,
            notes=notes,
        )
        db.add(row)
    else:
        row.ratio_numerator = num
        row.ratio_denominator = den
        row.adjustment_factor = factor
        row.applied = False
        row.applied_at = None
        row.notes = notes or row.notes
    await db.flush()
    return row


async def apply_pending_corporate_actions(
    db: AsyncSession,
    *,
    underlying_name: str | None = None,
) -> dict[str, Any]:
    """Apply corporate-action price/volume adjustments idempotently to pre-ex-date MarketCandles."""
    stmt = select(CorporateAction).order_by(CorporateAction.ex_date.asc())
    if underlying_name:
        stmt = stmt.where(CorporateAction.underlying_name == underlying_name.strip().upper())
    all_actions = (await db.scalars(stmt)).all()
    if not all_actions:
        return {"actions_processed": 0, "candles_adjusted": 0}

    by_underlying: dict[str, list[CorporateAction]] = {}
    for act in all_actions:
        by_underlying.setdefault(act.underlying_name, []).append(act)

    candles_adjusted = 0
    actions_applied = 0
    now = utc_now()

    for u_name, acts in by_underlying.items():
        if all(a.applied for a in acts):
            continue
        inst_ids = (
            await db.scalars(
                select(Instrument.id).where(
                    Instrument.underlying_name == u_name,
                    Instrument.instrument_type.in_(["INDEX", "EQ", "FUTIDX", "FUTSTK"]),
                )
            )
        ).all()
        if inst_ids:
            candle_rows = (
                await db.scalars(select(MarketCandle).where(MarketCandle.instrument_id.in_(inst_ids)))
            ).all()
            for bar in candle_rows:
                bar_date_ist = to_ist(bar.candle_ts).date()
                target_factor = Decimal("1.000000")
                for a in acts:
                    if bar_date_ist < a.ex_date and a.adjustment_factor > Decimal("0"):
                        target_factor *= a.adjustment_factor
                target_factor = target_factor.quantize(Decimal("0.000001"))
                cur_factor = (bar.adjustment_factor_applied or Decimal("1.000000")).quantize(Decimal("0.000001"))
                if cur_factor == target_factor or cur_factor <= Decimal("0"):
                    continue
                delta = target_factor / cur_factor
                inv = Decimal("1") / delta
                bar.open_price = max(Decimal("0.05"), (bar.open_price * delta).quantize(Decimal("0.05")))
                bar.high_price = max(Decimal("0.05"), (bar.high_price * delta).quantize(Decimal("0.05")))
                bar.low_price = max(Decimal("0.05"), (bar.low_price * delta).quantize(Decimal("0.05")))
                bar.close_price = max(Decimal("0.05"), (bar.close_price * delta).quantize(Decimal("0.05")))
                bar.volume = max(0, int(Decimal(bar.volume or 0) * inv))
                bar.adjustment_factor_applied = target_factor
                candles_adjusted += 1

        for a in acts:
            if not a.applied:
                a.applied = True
                a.applied_at = now
                actions_applied += 1

    if actions_applied > 0:
        await record_audit_log(
            db,
            action="CORPORATE_ACTION_APPLIED",
            resource_type="corporate_action",
            actor_user_id=None,
            details={"actions_applied": actions_applied, "candles_adjusted": candles_adjusted},
        )
    await db.commit()
    return {"actions_processed": actions_applied, "candles_adjusted": candles_adjusted}
