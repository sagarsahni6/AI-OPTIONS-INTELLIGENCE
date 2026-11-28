from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utc_now
from app.models.trading import TradeJournal


async def record_journal_entry(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    execution_mode: str,
    underlying_name: str,
    trading_symbol: str,
    strategy_code: str,
    market_regime: str,
    outcome_status: str,
    net_pnl_inr: Decimal = Decimal("0.00"),
    charges_inr: Decimal = Decimal("0.00"),
    slippage_inr: Decimal = Decimal("0.00"),
    entry_ts: datetime | None = None,
    exit_ts: datetime | None = None,
    proposal_id: uuid.UUID | None = None,
    decision_snapshot: dict[str, Any] | None = None,
    notes: str | None = None,
) -> TradeJournal:
    entry = TradeJournal(
        user_id=user_id,
        execution_mode=execution_mode,
        proposal_id=proposal_id,
        underlying_name=underlying_name,
        trading_symbol=trading_symbol,
        strategy_code=strategy_code,
        market_regime=market_regime,
        outcome_status=outcome_status,
        net_pnl_inr=net_pnl_inr.quantize(Decimal("0.01")),
        charges_inr=charges_inr.quantize(Decimal("0.01")),
        slippage_inr=slippage_inr.quantize(Decimal("0.01")),
        entry_ts=entry_ts,
        exit_ts=exit_ts or utc_now(),
        decision_snapshot=decision_snapshot or {},
        notes=notes,
    )
    db.add(entry)
    await db.flush()
    return entry
