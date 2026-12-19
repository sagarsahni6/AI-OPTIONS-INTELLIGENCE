"""Standalone Chaos-Day Verification Script for Phase 0 Safety Invariants.

Simulates production failure modes inside an isolated temporary SQLite database
using MockBrokerAdapter subclasses (live trading and real broker I/O stay OFF):
  1. Kill switch activation survives broker cancel_order BrokerError (C4)
  2. Crash after broker accept recovers PENDING_SUBMIT order by tag + SL (C3/H9)
  3. Concurrent monitor / exit race blocked by per-(user, position) lock (C6)
  4. Basket SELL leg rejection cancels resting orders and flattens fill (H8)
  5. Duplicate approval execution replay blocked by atomic CAS claim (C2)

Usage (from repository root):
  ./backend/.venv/Scripts/python.exe scripts/chaos_day_test.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import uuid
from decimal import Decimal
from pathlib import Path

CHAOS_SCRIP_ID = "CHAOS-TOK-1"  # fixture scrip id for the chaos harness

ROOT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


async def _run_chaos_scenarios(db_path: Path) -> None:
    os.environ["ENVIRONMENT"] = "test"
    os.environ["TRADING_MODE"] = "OFFLINE"
    os.environ["LIVE_EXECUTION_ENABLED"] = "false"
    os.environ["BROKER_ADAPTER"] = "mock"
    # Documentation-range IP: satisfies the STATIC_IP attestation's
    # registration requirement without triggering egress comparison.
    os.environ["ANGEL_STATIC_IP"] = "203.0.113.10"
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    os.environ["SYNC_DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["REDIS_URL"] = "redis://127.0.0.1:6399/15"

    from sqlalchemy import select

    import app.models
    from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
    from app.brokers.base import (
        BrokerOrderRequest,
        BrokerOrderResult,
        MarginEstimate,
        MarginLegRequest,
    )
    from app.compliance.service import (
        REQUIRED_COMPLIANCE_CHECKS,
        attest_compliance_check,
    )
    from app.core.config import (
        DataProvenance,
        TradingMode,
        apply_runtime_overrides,
        clear_runtime_overrides,
        get_settings,
    )
    from app.core.exceptions import BrokerError, ConflictError
    from app.core.locks import acquire_position_lock, clear_local_locks
    from app.core.security import hash_password
    from app.database.base import Base
    from app.database.session import get_engine, get_session_factory, reset_engine
    from app.execution.approval_service import ProposalApprovalService
    from app.execution.live_executor import LiveOrderExecutor
    from app.execution.live_monitor import LivePositionMonitor
    from app.execution.reconciler import reconcile_startup_state
    from app.models.market import Instrument
    from app.models.risk import RiskProfile
    from app.models.trading import BrokerOrder, Position, TradeProposal
    from app.models.user import User
    from app.risk.kill_switch import activate_kill_switch

    class _ChaosBroker(MockBrokerAdapter):
        def __init__(self, *, fail_cancel: bool = False, crash_first: bool = False, reject_sell: bool = False) -> None:
            super().__init__(initial_cash_inr=Decimal("2000000.00"))
            self.fail_cancel = fail_cancel
            self.crash_first = crash_first
            self.reject_sell = reject_sell
            self._crashed = False
            self.place_calls = 0

        async def get_margin(self, legs: list[MarginLegRequest]) -> MarginEstimate:
            est = await super().get_margin(legs)
            return MarginEstimate(
                total_margin_inr=est.total_margin_inr,
                span_margin_inr=est.span_margin_inr,
                exposure_margin_inr=est.exposure_margin_inr,
                is_estimated=False,
                provenance=DataProvenance.LIVE,
            )

        async def cancel_order(self, broker_order_id: str, variety: str = "NORMAL") -> BrokerOrderResult:
            if self.fail_cancel:
                raise BrokerError(f"Simulated broker timeout cancelling {broker_order_id}")
            return await super().cancel_order(broker_order_id, variety=variety)

        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            if self.reject_sell and order.side.upper() == "SELL" and order.order_tag and "FLT" not in order.order_tag:
                return BrokerOrderResult(
                    accepted=False,
                    uncertain=False,
                    broker_order_id=None,
                    status="REJECTED",
                    message="Simulated short-leg RMS rejection",
                )
            self.place_calls += 1
            res = await super().place_order(order)
            if self.crash_first and not self._crashed:
                self._crashed = True
                raise asyncio.CancelledError("Simulated crash before final commit")
            return res

    get_settings.cache_clear()
    reset_engine()
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        session_factory = get_session_factory()
        async with session_factory() as db:
            user = User(
                email="chaos@aioptions.in",
                username="chaos_operator",
                full_name="Chaos Test Operator",
                password_hash=hash_password("ChaosStrong#2026"),
                role="ADMIN",
                is_active=True,
            )
            db.add(user)
            await db.flush()
            db.add(
                RiskProfile(
                    user_id=user.id,
                    capital_inr=Decimal("2000000.00"),
                    risk_per_trade_pct=Decimal("2.00"),
                    max_risk_per_trade_pct=Decimal("5.00"),
                    intraday_risk_pct=Decimal("2.00"),
                    daily_loss_limit_pct=Decimal("20.00"),
                    weekly_loss_limit_pct=Decimal("30.00"),
                    max_simultaneous_positions=6,
                    max_open_exposure_pct=Decimal("90.00"),
                )
            )
            # Vault-bound Angel credentials (M-14): attestation and the
            # R15/R16 risk checks require a credential row with a static IP.
            from app.core.config import get_settings as _get_settings
            from app.core.security import CryptoVault
            from app.models import EncryptedBrokerCredential

            db.add(
                EncryptedBrokerCredential(
                    user_id=user.id,
                    broker_name="angel_one",
                    encrypted_payload=CryptoVault(_get_settings().encryption_master_key).encrypt_dict(
                        {"api_key": "k", "client_id": "A1", "password": "p", "totp_secret": "JBSWY3DPEHPK3PXP"},
                        aad=f"{user.id}:angel_one",
                    ),
                    static_ip_registered="203.0.113.10",
                    is_active=True,
                )
            )
            await db.flush()
            for code, _ in REQUIRED_COMPLIANCE_CHECKS:
                await attest_compliance_check(
                    db, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="chaos-day"
                )
            await db.commit()
            uid = user.id

            # Scenario 1: Kill switch during cancel failure
            open_bo = BrokerOrder(
                user_id=uid,
                idempotency_key=f"chaos-open-{uuid.uuid4().hex}",
                broker_name="angel_one",
                broker_order_id="CHAOS-BO-1",
                order_tag="CH_OPEN_1",
                exchange="NFO",
                trading_symbol="NIFTY26DEC24500CE",
                symbol_token="50001",
                side="BUY",
                order_type="LIMIT",
                product_type="INTRADAY",
                quantity=75,
                status="OPEN",
            )
            db.add(open_bo)
            await db.commit()
            open_bo_id = open_bo.id

            ks_res = await activate_kill_switch(
                db,
                user_id=uid,
                reason="Chaos cancel timeout check",
                trigger_source="CHAOS_DAY",
                broker=_ChaosBroker(fail_cancel=True),
            )
            assert ks_res["kill_switch_active"] is True
            assert str(open_bo_id) in ks_res["uncertain_order_ids"]
            prof = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == uid))
            assert prof is not None and prof.kill_switch_active is True
            prof.kill_switch_active = False
            bo_reloaded = await db.get(BrokerOrder, open_bo_id)
            assert bo_reloaded is not None and bo_reloaded.status == "UNCERTAIN_RECONCILE"
            bo_reloaded.status = "CANCELLED"
            await db.commit()
            print("[PASS] Scenario 1: Kill switch persists active flag despite broker cancel_order exception")

            try:
                apply_runtime_overrides(
                    trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
                    live_execution_enabled=True,
                    broker_adapter="angel_one",
                    angel_static_ip="203.0.113.10",
                    # Chaos harness exercises failure modes, not the
                    # promotion ladder (covered by the pytest suite).
                    strategy_enforce_promotion_gate=False,
                    ladder_enforce_live_gate=False,
                )
                crash_broker = _ChaosBroker(crash_first=True)
                svc = ProposalApprovalService(crash_broker)
                await svc.market_svc.sync_instruments(db)
                _all_ces = (
                    await db.scalars(
                        select(Instrument)
                        .where(
                            Instrument.underlying_name == "NIFTY",
                            Instrument.option_type == "CE",
                            Instrument.strike_price >= Decimal(24500),
                        )
                        .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
                    )
                ).all()
                # Basket legs must share one expiry: take the first two
                # strikes of the nearest expiry.
                _nearest_expiry = _all_ces[0].expiry_date
                ces = [c for c in _all_ces if c.expiry_date == _nearest_expiry][:2]
                assert len(ces) == 2
                sym0, sym1 = ces[0].trading_symbol, ces[1].trading_symbol

                # Scenario 2: Crash after broker accept + startup reconciliation by tag
                # Explicit tight stop/target: default-width stops fail the
                # honest R16 expectancy hurdle (as they should).
                _chain = await svc.market_svc.get_option_chain_raw(db, "NIFTY")
                _ltp0 = next(
                    Decimal(str(st["CE"]["ltp"]))
                    for st in _chain["strikes"]
                    if st["CE"] and st["CE"]["trading_symbol"] == sym0
                )
                prop = await svc.create_proposal(
                    db,
                    user_id=uid,
                    trading_symbol=sym0,
                    side="BUY",
                    stop_loss_price=_ltp0 - Decimal("2.50"),
                    target_price=_ltp0 + Decimal("5.00"),
                    analysis_snapshot={"expected_value_inr": "5000.00"},
                )
                app = await svc.approve_proposal(db, user_id=uid, proposal_id=prop.id)
                prop_id, app_id = prop.id, app.id
                executor = LiveOrderExecutor(crash_broker)
                try:
                    await executor.execute_approved_proposal(db, user_id=uid, proposal_id=prop_id, approval_id=app_id)
                    raise AssertionError("Expected simulated crash CancelledError")
                except asyncio.CancelledError:
                    pass

                await reconcile_startup_state(db, broker=crash_broker)
                db.expire_all()
                prop_after = await db.get(TradeProposal, prop_id)
                pos_after = await db.scalar(select(Position).where(Position.proposal_id == prop_id))
                assert prop_after is not None and prop_after.status == "EXECUTED"
                assert pos_after is not None and pos_after.sl_broker_order_id is not None
                pos_id = pos_after.id
                print("[PASS] Scenario 2: Crash-orphan PENDING_SUBMIT recovered by tag + resting SL attached")

                # Scenario 5: Replay attack blocked
                try:
                    await executor.execute_approved_proposal(
                        db, user_id=uid, proposal_id=prop_id, approval_id=app_id, idempotency_key="replay-key"
                    )
                    raise AssertionError("Expected ConflictError on replay")
                except ConflictError:
                    pass
                print("[PASS] Scenario 5: Replay execution blocked by atomic approval CAS claim")

                # Scenario 3: Concurrent monitor exit lock contention
                clear_local_locks()
                pos_after.current_price = Decimal("1.00")
                pos_after.stop_loss_price = Decimal("50.00")
                await db.commit()
                lock_broker = _ChaosBroker()
                async with acquire_position_lock(uid, pos_id, ttl_seconds=30) as acquired:
                    assert acquired is True
                    mon_res = await LivePositionMonitor(lock_broker).monitor_user_positions(db, user_id=uid)
                    assert mon_res["exited"] == []
                    assert lock_broker.place_calls == 0
                print("[PASS] Scenario 3: Duplicate monitor exit blocked cleanly by per-position lock")

                # Scenario 4: Partial basket SELL reject -> flatten BUY leg
                pos_after.status = "CLOSED"
                await db.commit()
                sell_fail_broker = _ChaosBroker(reject_sell=True)
                b_svc = ProposalApprovalService(sell_fail_broker)
                b_prop = await b_svc.create_proposal(
                    db,
                    user_id=uid,
                    trading_symbol=sym0,
                    strategy_code="BULL_CALL_SPREAD",
                    legs_override=[
                        {"trading_symbol": sym0, "side": "BUY", "ratio": 1},
                        {"trading_symbol": sym1, "side": "SELL", "ratio": 1},
                    ],
                    analysis_snapshot={"expected_value_inr": "5000.00"},
                )
                b_app = await b_svc.approve_proposal(db, user_id=uid, proposal_id=b_prop.id)
                b_res = await LiveOrderExecutor(
                    sell_fail_broker, hedge_poll_attempts=2, hedge_poll_interval_s=0.01
                ).execute_approved_proposal(db, user_id=uid, proposal_id=b_prop.id, approval_id=b_app.id)
                assert b_res["aborted"] is True and b_res["status"] == "PARTIAL_ABORTED"
                assert any(act["action"] == "FLATTEN" for act in b_res["cleanup_actions"])
                print("[PASS] Scenario 4: Partial basket failure triggered marketable-limit FLATTEN & PARTIAL_ABORTED")
            finally:
                clear_runtime_overrides()
                clear_local_locks()
    finally:
        await engine.dispose()
        reset_engine()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="aioi-chaos-", ignore_cleanup_errors=True) as tmpdir:
        db_file = Path(tmpdir) / "chaos_day.db"
        asyncio.run(_run_chaos_scenarios(db_file))
    print("ALL CHAOS-DAY VERIFICATION SCENARIOS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
