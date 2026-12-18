"""Execution slippage reporting vs arrival mid price."""

from __future__ import annotations

import math
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utc_now
from app.models.trading import BrokerOrder, Execution


def compute_fill_slippage(
    *,
    side: str,
    fill_price: Decimal,
    quantity: int,
    arrival_mid: Decimal | None,
) -> tuple[Decimal | None, Decimal | None]:
    """Return (adverse_slippage_inr, adverse_slippage_bps) relative to arrival_mid.

    Positive values represent execution cost beyond arrival mid; negative values indicate
    price improvement inside mid.
    """
    if arrival_mid is None or arrival_mid <= Decimal("0") or fill_price <= Decimal("0") or quantity <= 0:
        return None, None
    qty_dec = Decimal(quantity)
    is_buy = side.strip().upper() == "BUY"
    diff = (fill_price - arrival_mid) if is_buy else (arrival_mid - fill_price)
    slippage_inr = (diff * qty_dec).quantize(Decimal("0.01"))
    slippage_bps = ((diff / arrival_mid) * Decimal("10000")).quantize(Decimal("0.01"))
    return slippage_inr, slippage_bps


async def build_weekly_slippage_report(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    days: int = 7,
) -> dict[str, Any]:
    """Aggregate live execution slippage vs arrival mid over the lookback window."""
    lookback_days = max(1, min(90, int(days)))
    now = utc_now()
    since = now - timedelta(days=lookback_days)

    rows = (
        await db.execute(
            select(Execution, BrokerOrder)
            .join(BrokerOrder, Execution.broker_order_id_fk == BrokerOrder.id)
            .where(
                BrokerOrder.user_id == user_id,
                Execution.executed_at >= since,
            )
            .order_by(desc(Execution.executed_at))
        )
    ).all()

    total_fills = len(rows)
    benchmarked_bps: list[float] = []
    total_slippage_inr = Decimal("0.00")
    total_qty = 0
    by_purpose: dict[str, dict[str, Any]] = {}
    by_side: dict[str, dict[str, Any]] = {}
    recent_fills: list[dict[str, Any]] = []

    for exe, order in rows:
        total_qty += int(exe.quantity)
        purpose = (order.order_purpose or "ENTRY").upper()
        side = (exe.side or order.side or "").upper()
        slip_inr = exe.slippage_vs_mid_inr
        slip_bps = exe.slippage_bps

        if slip_inr is not None:
            total_slippage_inr += slip_inr
        if slip_bps is not None:
            benchmarked_bps.append(float(slip_bps))

        for bucket_map, key in ((by_purpose, purpose), (by_side, side)):
            bucket = bucket_map.setdefault(
                key,
                {
                    "fills": 0,
                    "benchmarked_fills": 0,
                    "quantity": 0,
                    "total_slippage_inr": Decimal("0.00"),
                    "_bps_list": [],
                },
            )
            bucket["fills"] += 1
            bucket["quantity"] += int(exe.quantity)
            if slip_inr is not None:
                bucket["total_slippage_inr"] += slip_inr
            if slip_bps is not None:
                bucket["benchmarked_fills"] += 1
                bucket["_bps_list"].append(float(slip_bps))

        if len(recent_fills) < 25:
            recent_fills.append(
                {
                    "execution_id": str(exe.id),
                    "order_id": str(order.id),
                    "trading_symbol": exe.trading_symbol,
                    "side": side,
                    "order_purpose": purpose,
                    "order_type": order.order_type,
                    "quantity": exe.quantity,
                    "fill_price": str(exe.fill_price),
                    "arrival_mid_price": str(exe.arrival_mid_price) if exe.arrival_mid_price is not None else None,
                    "slippage_vs_mid_inr": str(slip_inr) if slip_inr is not None else None,
                    "slippage_bps": str(slip_bps) if slip_bps is not None else None,
                    "executed_at": exe.executed_at.isoformat(),
                }
            )

    def _summarize_bps(values: list[float]) -> tuple[float, float, float]:
        if not values:
            return 0.0, 0.0, 0.0
        sorted_vals = sorted(values)
        n = len(sorted_vals)
        mean_v = sum(sorted_vals) / n
        mid_idx = n // 2
        median_v = (
            sorted_vals[mid_idx]
            if n % 2 == 1
            else (sorted_vals[mid_idx - 1] + sorted_vals[mid_idx]) / 2.0
        )
        p95_idx = min(n - 1, max(0, math.ceil(0.95 * n) - 1))
        return round(mean_v, 2), round(median_v, 2), round(sorted_vals[p95_idx], 2)

    mean_bps, median_bps, p95_bps = _summarize_bps(benchmarked_bps)

    def _finalize_breakdown(raw: dict[str, dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in raw.items():
            m, med, p95 = _summarize_bps(v["_bps_list"])
            out[k] = {
                "fills": v["fills"],
                "benchmarked_fills": v["benchmarked_fills"],
                "quantity": v["quantity"],
                "total_slippage_inr": str(v["total_slippage_inr"].quantize(Decimal("0.01"))),
                "mean_slippage_bps": m,
                "median_slippage_bps": med,
                "p95_slippage_bps": p95,
            }
        return out

    return {
        "window_days": lookback_days,
        "since_utc": since.isoformat(),
        "until_utc": now.isoformat(),
        "total_fills": total_fills,
        "benchmarked_fills": len(benchmarked_bps),
        "total_quantity": total_qty,
        "total_slippage_vs_mid_inr": str(total_slippage_inr.quantize(Decimal("0.01"))),
        "mean_slippage_bps": mean_bps,
        "median_slippage_bps": median_bps,
        "p95_slippage_bps": p95_bps,
        "by_purpose": _finalize_breakdown(by_purpose),
        "by_side": _finalize_breakdown(by_side),
        "recent_fills": recent_fills,
    }
