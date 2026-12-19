"""Hash-bound, MFA-gated square-off-all (Phase C6).

Fail-closed contract:
- The preview snapshots every exitable open position (live ``Position`` rows
  in OPEN/EXIT_REJECTED plus paper ``PaperPosition`` rows in OPEN) and binds
  them into a SHA-256 ``snapshot_hash`` over sorted
  ``MODE:id:quantity:status`` entries.
- Execution recomputes the hash from current DB state; any drift (a position
  opened, closed, resized, or changed status since preview) returns 409 with
  zero exits. A second POST with the same hash therefore fails naturally
  once positions have moved.
- MFA step-up and role checks happen in the API layer before this module
  runs. An active kill switch does NOT block square-off (it is
  risk-reducing) but is recorded in the audit trail.
- Each position exits independently through the existing live/paper exit
  paths; one failure never aborts the rest.
"""

from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import CANONICAL_PENDING_ORDER_STATUSES, BrokerAdapter, normalize_broker_order_status
from app.core.exceptions import AppError, ConflictError, SafetyViolationError
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.execution.live_exit import submit_live_position_exit
from app.models.paper import PaperAccount, PaperPosition
from app.models.trading import BrokerOrder, Position
from app.paper_trading.engine import PaperTradingEngine
from app.risk.kill_switch import get_or_create_risk_profile

logger = get_logger(__name__)

LIVE_EXITABLE_STATUSES = ("OPEN", "EXIT_REJECTED")


def compute_snapshot_hash(entries: list[tuple[str, uuid.UUID, int, str]]) -> str:
    """SHA-256 over sorted ``MODE:id:quantity:status`` snapshot entries."""
    canonical = "|".join(
        f"{mode}:{pid}:{qty}:{status}" for mode, pid, qty, status in sorted(entries, key=lambda e: (e[0], str(e[1])))
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _load_open_positions(
    db: AsyncSession, *, user_id: uuid.UUID
) -> tuple[list[Position], list[PaperPosition]]:
    live_rows = list(
        (
            await db.scalars(
                select(Position)
                .where(Position.user_id == user_id, Position.status.in_(LIVE_EXITABLE_STATUSES))
                .order_by(Position.opened_at.asc())
            )
        ).all()
    )
    paper_rows: list[PaperPosition] = []
    account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if account is not None:
        paper_rows = list(
            (
                await db.scalars(
                    select(PaperPosition)
                    .where(PaperPosition.paper_account_id == account.id, PaperPosition.status == "OPEN")
                    .order_by(PaperPosition.opened_at.asc())
                )
            ).all()
        )
    return live_rows, paper_rows


def _snapshot_entries(
    live_rows: list[Position], paper_rows: list[PaperPosition]
) -> list[tuple[str, uuid.UUID, int, str]]:
    entries = [("LIVE", p.id, int(p.quantity), p.status) for p in live_rows]
    entries += [("PAPER", p.id, int(p.quantity), p.status) for p in paper_rows]
    return entries


async def _load_blockers(
    db: AsyncSession, *, user_id: uuid.UUID
) -> tuple[list[Position], list[BrokerOrder]]:
    """Non-exitable open exposure that square-off must surface (M-19)."""
    blocked_positions = list(
        (
            await db.scalars(
                select(Position)
                .where(
                    Position.user_id == user_id,
                    Position.status.in_(["EXIT_PENDING", "UNCERTAIN_RECONCILE"]),
                )
                .order_by(Position.opened_at.asc())
            )
        ).all()
    )
    pending_entries = list(
        (
            await db.scalars(
                select(BrokerOrder)
                .where(
                    BrokerOrder.user_id == user_id,
                    BrokerOrder.order_purpose == "ENTRY",
                    BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
                )
                .order_by(BrokerOrder.created_at.asc())
            )
        ).all()
    )
    return blocked_positions, pending_entries


def _blocker_entries(
    blocked_positions: list[Position], pending_entries: list[BrokerOrder]
) -> list[tuple[str, uuid.UUID, int, str]]:
    entries = [("BLOCKER_POS", p.id, int(p.quantity), p.status) for p in blocked_positions]
    entries += [("BLOCKER_ORD", o.id, int(o.quantity), o.status) for o in pending_entries]
    return entries


async def build_square_off_preview(db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
    """Snapshot of every exitable open position plus its binding hash."""
    live_rows, paper_rows = await _load_open_positions(db, user_id=user_id)
    positions: list[dict[str, Any]] = []
    total_unrealized = Decimal("0.00")
    for pos in live_rows:
        total_unrealized += pos.unrealized_pnl_inr or Decimal("0.00")
        positions.append(
            {
                "id": str(pos.id),
                "trading_symbol": pos.trading_symbol,
                "underlying_name": pos.underlying_name,
                "quantity": int(pos.quantity),
                "side": pos.side,
                "unrealized_pnl_inr": str((pos.unrealized_pnl_inr or Decimal("0.00")).quantize(Decimal("0.01"))),
                "holding_mode": pos.holding_mode,
                "execution_mode": "LIVE",
                "status": pos.status,
                "basket_id": str(pos.basket_id) if pos.basket_id else None,
            }
        )
    for pos in paper_rows:
        total_unrealized += pos.unrealized_pnl_inr or Decimal("0.00")
        positions.append(
            {
                "id": str(pos.id),
                "trading_symbol": pos.trading_symbol,
                "underlying_name": pos.underlying_name,
                "quantity": int(pos.quantity),
                "side": pos.side,
                "unrealized_pnl_inr": str((pos.unrealized_pnl_inr or Decimal("0.00")).quantize(Decimal("0.01"))),
                # Paper rows are flagged PAPER so the UI can never confuse a
                # simulated exit with a broker exit.
                "holding_mode": "PAPER",
                "position_holding_mode": pos.holding_mode,
                "execution_mode": "PAPER",
                "status": pos.status,
                "basket_id": str(pos.basket_id) if pos.basket_id else None,
            }
        )
    blocked_positions, pending_entries = await _load_blockers(db, user_id=user_id)
    blockers: list[dict[str, Any]] = []
    for pos in blocked_positions:
        blockers.append(
            {
                "kind": "POSITION_NOT_EXITABLE",
                "id": str(pos.id),
                "trading_symbol": pos.trading_symbol,
                "quantity": int(pos.quantity),
                "side": pos.side,
                "status": pos.status,
                "detail": (
                    "exit already in flight; square-off will not double-exit"
                    if pos.status == "EXIT_PENDING"
                    else "exit outcome uncertain; reconcile before square-off can include it"
                ),
            }
        )
    for order in pending_entries:
        blockers.append(
            {
                "kind": "PENDING_ENTRY_ORDER",
                "id": str(order.id),
                "trading_symbol": order.trading_symbol,
                "quantity": int(order.quantity),
                "side": order.side,
                "status": order.status,
                "detail": "resting entry order; square-off cancels it before exiting positions",
            }
        )
    return {
        "positions": positions,
        "count": len(positions),
        "blockers": blockers,
        "has_blockers": bool(blockers),
        "total_unrealized_pnl_inr": str(total_unrealized.quantize(Decimal("0.01"))),
        "snapshot_hash": compute_snapshot_hash(
            _snapshot_entries(live_rows, paper_rows) + _blocker_entries(blocked_positions, pending_entries)
        ),
        "generated_at": utc_now().isoformat(),
    }


async def execute_square_off_all(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    snapshot_hash: str,
) -> dict[str, Any]:
    """Exit every position bound by ``snapshot_hash``; 409 (zero exits) on drift.

    Caller (API layer) must already have enforced role + fresh MFA step-up
    and explicit confirmation.
    """
    live_rows, paper_rows = await _load_open_positions(db, user_id=user_id)
    blocked_positions, pending_entries = await _load_blockers(db, user_id=user_id)
    current_hash = compute_snapshot_hash(
        _snapshot_entries(live_rows, paper_rows) + _blocker_entries(blocked_positions, pending_entries)
    )
    if not snapshot_hash or snapshot_hash != current_hash:
        await record_audit_log(
            db,
            action="SQUARE_OFF_ALL_REJECTED_STALE_SNAPSHOT",
            resource_type="position",
            actor_user_id=user_id,
            resource_id=str(user_id),
            details={"provided_hash": snapshot_hash, "current_hash": current_hash, "exits_attempted": 0},
        )
        await db.commit()
        raise ConflictError(
            "Open positions changed since the square-off preview; re-preview before exiting",
            code="SNAPSHOT_HASH_MISMATCH",
        )

    profile = await get_or_create_risk_profile(db, user_id)
    kill_switch_active = bool(profile.kill_switch_active)

    results: list[dict[str, Any]] = []
    paper_engine = PaperTradingEngine(broker)

    # M-19: cancel non-terminal ENTRY orders first so a resting entry
    # cannot fill into a new position after square-off "succeeds".
    # Then reconcile and re-verify the exitable set is unchanged.
    exitable_hash_before = compute_snapshot_hash(_snapshot_entries(live_rows, paper_rows))
    cancelled_entry_orders: list[dict[str, Any]] = []
    for order in pending_entries:
        cancel_entry: dict[str, Any] = {
            "order_id": str(order.id),
            "trading_symbol": order.trading_symbol,
            "status": "CANCEL_UNCONFIRMED",
        }
        if order.broker_order_id:
            try:
                c_res = await broker.cancel_order(order.broker_order_id)
                if c_res.accepted:
                    order.status = "CANCEL_REQUESTED"
                    for _attempt in range(8):
                        st = await broker.get_order_status(order.broker_order_id)
                        if st is None:
                            break
                        norm = normalize_broker_order_status(
                            st.status, filled_quantity=st.filled_quantity, quantity=st.quantity
                        )
                        order.filled_quantity = max(order.filled_quantity, int(st.filled_quantity or 0))
                        if norm in {"CANCELLED", "REJECTED", "COMPLETE"}:
                            order.status = norm
                            cancel_entry["status"] = norm
                            break
                        import asyncio as _asyncio

                        await _asyncio.sleep(0.01)
            except Exception as exc:  # noqa: BLE001
                order.status = "UNCERTAIN_RECONCILE"
                cancel_entry["status"] = "CANCEL_ERROR"
                cancel_entry["detail"] = str(exc)
        else:
            order.status = "UNCERTAIN_RECONCILE"
        cancelled_entry_orders.append(cancel_entry)
    if cancelled_entry_orders:
        await db.commit()
        from app.execution.reconciler import reconcile_orders_and_trades

        try:
            await reconcile_orders_and_trades(db, broker=broker, user_id=user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("square_off_reconcile_after_cancel_failed", error=str(exc))
        live_rows, paper_rows = await _load_open_positions(db, user_id=user_id)
        if compute_snapshot_hash(_snapshot_entries(live_rows, paper_rows)) != exitable_hash_before:
            await record_audit_log(
                db,
                action="SQUARE_OFF_ALL_REJECTED_STALE_SNAPSHOT",
                resource_type="position",
                actor_user_id=user_id,
                resource_id=str(user_id),
                details={
                    "provided_hash": snapshot_hash,
                    "reason": "exitable set changed after entry-order cancellation",
                    "cancelled_entry_orders": cancelled_entry_orders,
                    "exits_attempted": 0,
                },
            )
            await db.commit()
            raise ConflictError(
                "Positions changed while cancelling pending entries; re-preview before exiting",
                code="SNAPSHOT_HASH_MISMATCH",
            )

    # Capture plain identifiers up front: per-position exits commit, and ORM
    # attribute access after a commit must never trigger a lazy load.
    # H-04: buy-to-cover SELL positions first, BUY hedges last.
    live_targets = [
        (p.id, p.trading_symbol)
        for p in sorted(live_rows, key=lambda p: 0 if p.side.upper() == "SELL" else 1)
    ]
    paper_targets = [(p.id, p.trading_symbol) for p in paper_rows]

    for pos_id, pos_symbol in live_targets:
        entry: dict[str, Any] = {
            "position_id": str(pos_id),
            "trading_symbol": pos_symbol,
            "execution_mode": "LIVE",
            "status": "FAILED",
            "detail": "",
        }
        try:
            fresh = await db.get(Position, pos_id)
            if fresh is None or fresh.status not in LIVE_EXITABLE_STATUSES:
                entry["status"] = "SKIPPED"
                entry["detail"] = f"position no longer exitable (status={getattr(fresh, 'status', 'MISSING')})"
            else:
                res = await submit_live_position_exit(
                    db,
                    broker=broker,
                    pos=fresh,
                    user_id=user_id,
                    actor_user_id=user_id,
                    reason="SQUARE_OFF_ALL",
                )
                res_status = str(res.get("status") or "")
                if res_status == "EXIT_PENDING":
                    # Distinct from a filled/closed exit (M-19).
                    entry["status"] = "EXIT_SUBMITTED"
                    entry["detail"] = "exit order submitted; awaiting broker reconciliation"
                elif res_status == "UNCERTAIN_RECONCILE":
                    entry["status"] = "FAILED"
                    entry["detail"] = "exit outcome uncertain; broker reconciliation required"
                else:
                    entry["status"] = "FAILED"
                    entry["detail"] = str(res.get("message") or f"exit rejected (status={res_status})")
                entry["order_id"] = res.get("order_id")
        except ConflictError as exc:
            await db.rollback()
            entry["status"] = "SKIPPED"
            entry["detail"] = exc.message
        except AppError as exc:
            await db.rollback()
            entry["status"] = "FAILED"
            entry["detail"] = exc.message
        except Exception as exc:  # one failure must never abort the rest
            await db.rollback()
            logger.warning("square_off_live_exit_failed", position_id=str(pos_id), error=str(exc))
            entry["status"] = "FAILED"
            entry["detail"] = f"exit failed: {exc}"
        results.append(entry)

    for pos_id, pos_symbol in paper_targets:
        entry = {
            "position_id": str(pos_id),
            "trading_symbol": pos_symbol,
            "execution_mode": "PAPER",
            "status": "FAILED",
            "detail": "",
        }
        try:
            fresh_paper = await db.get(PaperPosition, pos_id)
            if fresh_paper is None or fresh_paper.status != "OPEN":
                entry["status"] = "SKIPPED"
                entry["detail"] = f"position no longer open (status={getattr(fresh_paper, 'status', 'MISSING')})"
            else:
                res = await paper_engine.exit_position(
                    db,
                    user_id=user_id,
                    position_id=pos_id,
                    exit_reason="SQUARE_OFF_ALL",
                )
                entry["status"] = "EXITED"
                entry["detail"] = f"paper exit filled at {res.get('exit_price')}; net PnL {res.get('net_pnl_inr')}"
                entry["net_pnl_inr"] = res.get("net_pnl_inr")
        except SafetyViolationError as exc:
            await db.rollback()
            entry["status"] = "SKIPPED" if exc.code == "POSITION_CLOSED" else "FAILED"
            entry["detail"] = exc.message
        except AppError as exc:
            await db.rollback()
            entry["status"] = "FAILED"
            entry["detail"] = exc.message
        except Exception as exc:
            await db.rollback()
            logger.warning("square_off_paper_exit_failed", position_id=str(pos_id), error=str(exc))
            entry["status"] = "FAILED"
            entry["detail"] = f"exit failed: {exc}"
        results.append(entry)

    exited_count = sum(1 for r in results if r["status"] == "EXITED")
    submitted_count = sum(1 for r in results if r["status"] == "EXIT_SUBMITTED")
    failed_count = sum(1 for r in results if r["status"] == "FAILED")
    skipped_count = sum(1 for r in results if r["status"] == "SKIPPED")
    remaining_blockers_positions, remaining_blockers_orders = await _load_blockers(db, user_id=user_id)
    remaining_blockers = [
        {"kind": "POSITION_NOT_EXITABLE", "id": str(p.id), "trading_symbol": p.trading_symbol, "status": p.status}
        for p in remaining_blockers_positions
    ] + [
        {"kind": "PENDING_ENTRY_ORDER", "id": str(o.id), "trading_symbol": o.trading_symbol, "status": o.status}
        for o in remaining_blockers_orders
    ]
    await record_audit_log(
        db,
        action="SQUARE_OFF_ALL_EXECUTED",
        resource_type="position",
        actor_user_id=user_id,
        resource_id=str(user_id),
        details={
            "snapshot_hash": snapshot_hash,
            "kill_switch_active": kill_switch_active,
            "exited_count": exited_count,
            "submitted_count": submitted_count,
            "failed_count": failed_count,
            "skipped_count": skipped_count,
            "cancelled_entry_orders": cancelled_entry_orders,
            "remaining_blockers": remaining_blockers,
            "results": results,
        },
    )
    await db.commit()
    return {
        "results": results,
        "exited_count": exited_count,
        "submitted_count": submitted_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "cancelled_entry_orders": cancelled_entry_orders,
        "remaining_blockers": remaining_blockers,
        "kill_switch_active": kill_switch_active,
        "snapshot_hash": snapshot_hash,
    }
