"""Telegram Alerts enhancement tests (outbox, webhook hardening, digests, stalls)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.config import apply_runtime_overrides, clear_runtime_overrides
from app.core.time_utils import utc_now
from app.models.risk import RiskProfile
from app.models.system import NotificationDelivery, NotificationEvent, TelegramActionToken
from app.notifications.dispatcher import deliver_due, deliver_event_now, repeat_unacknowledged_criticals
from app.notifications.service import DeliveryResult, NotificationService, NotificationType, telegram_configured
from app.notifications.telegram import (
    TelegramNotificationChannel,
    app_url,
    create_action_token,
    peek_action_token,
    redeem_action_token,
    sender_is_allowed,
    sign_telegram_action,
    verify_telegram_action,
)

USER_ID = uuid.uuid4()


def _enable_telegram(**extra: Any) -> None:
    apply_runtime_overrides(
        telegram_enabled=True,
        telegram_bot_token="123:test-token",
        telegram_chat_id="99999",
        telegram_webhook_secret="wh-secret",
        frontend_base_url="https://app.example.in",
        **extra,
    )


async def _emit(db, *, event_type=NotificationType.ORDER_ACCEPTED, dedup_key="t-1", severity="INFO", payload=None):  # noqa: ANN001, ANN202
    return await NotificationService().emit(
        db,
        user_id=USER_ID,
        event_type=event_type,
        title="Test",
        message="ok",
        dedup_key=dedup_key,
        severity=severity,
        payload=payload or {},
    )


def _event_row(**kw: Any) -> NotificationEvent:
    base: dict[str, Any] = {
        "user_id": USER_ID,
        "event_type": "ORDER_ACCEPTED",
        "severity": "INFO",
        "title": "Filled",
        "message": "ok",
        "dedup_key": "row-1",
        "channel": "in_app",
        "is_read": False,
        "payload": {},
        "sent_at": utc_now(),
    }
    base.update(kw)
    return NotificationEvent(**base)


# --------------------------------------------------------------------------- signing
def test_v2_signature_roundtrip_and_tamper() -> None:
    signed = sign_telegram_action("EXIT_PAPER:pos-1", "secret")
    assert signed.startswith("v2|EXIT_PAPER:pos-1|")
    assert verify_telegram_action(signed, "secret") == "EXIT_PAPER:pos-1"
    assert verify_telegram_action(signed + "x", "secret") is None
    assert verify_telegram_action(signed, "other") is None


def test_v2_signature_expiry() -> None:
    signed = sign_telegram_action("EXIT_PAPER:pos-1", "secret", ttl_seconds=-5)
    assert verify_telegram_action(signed, "secret") is None


# --------------------------------------------------------------------------- channel
@pytest.mark.asyncio
async def test_channel_429_reports_retry_after() -> None:
    _enable_telegram()
    try:

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}}
            )

        ch = TelegramNotificationChannel(transport=httpx.MockTransport(handler))
        result = await ch.send(_event_row())
        assert result.ok is False
        assert result.permanent is False
        assert result.retry_after_seconds == 7
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_channel_400_is_permanent_and_200_returns_message_id() -> None:
    _enable_telegram()
    try:

        def bad(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})

        ch = TelegramNotificationChannel(transport=httpx.MockTransport(bad))
        result = await ch.send(_event_row())
        assert result.ok is False and result.permanent is True

        def ok(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

        ch2 = TelegramNotificationChannel(transport=httpx.MockTransport(ok))
        result2 = await ch2.send(_event_row())
        assert result2.ok is True and result2.provider_message_id == "42"
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_approval_card_is_actionable() -> None:
    _enable_telegram()
    try:
        captured: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured.append(_json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        ch = TelegramNotificationChannel(transport=httpx.MockTransport(handler))
        await ch.send(
            _event_row(
                event_type="TRADE_APPROVAL_PENDING",
                severity="WARNING",
                title="Approval required: IRON_CONDOR NIFTY",
                payload={
                    "proposal_id": "p-1",
                    "strategy_name": "IRON_CONDOR",
                    "side": "SELL",
                    "quantity": 65,
                    "expected_value_inr": 1234.5,
                    "max_loss_inr": 5000,
                    "estimated_margin_inr": 45000,
                    "estimated_charges_inr": 180,
                    "expires_at": (utc_now() + timedelta(minutes=4)).isoformat(),
                    "legs": [{"side": "SELL", "quantity": 65, "option_type": "CE", "strike": 26000}],
                },
            )
        )
        text = captured[0]["text"]
        assert "EV after costs" in text and "1,234" in text
        assert "Max loss" in text and "Margin" in text
        assert "Expires" in text and "left" in text
        btn = captured[0]["reply_markup"]["inline_keyboard"][0][0]
        assert "url" in btn and "proposal_id=p-1" in btn["url"]
    finally:
        clear_runtime_overrides()


def test_app_url_deep_link_rules() -> None:
    apply_runtime_overrides(frontend_base_url="http://localhost:3000")
    try:
        assert app_url("/approvals") is None
    finally:
        clear_runtime_overrides()
    apply_runtime_overrides(frontend_base_url="https://app.example.in/")
    try:
        assert app_url("/approvals?proposal_id=x") == "https://app.example.in/approvals?proposal_id=x"
    finally:
        clear_runtime_overrides()


def test_sender_allowlist() -> None:
    _enable_telegram(telegram_allowed_user_ids="555")
    try:
        assert sender_is_allowed(from_id=99999, chat_id=99999) is True
        assert sender_is_allowed(from_id=555, chat_id=123) is True
        assert sender_is_allowed(from_id=777, chat_id=123) is False
        assert sender_is_allowed(from_id=None, chat_id=None) is False
    finally:
        clear_runtime_overrides()


# --------------------------------------------------------------------------- outbox
class _FakeChannel:
    def __init__(self, result: DeliveryResult) -> None:
        self._result = result
        self.sent: list[Any] = []

    async def send(self, event, db=None):  # noqa: ANN001, ANN202
        self.sent.append(event)
        return self._result


@pytest.mark.asyncio
async def test_emit_creates_outbox_and_dispatcher_delivers(db_session) -> None:
    _enable_telegram()
    try:
        row = await _emit(db_session, dedup_key="t-outbox-1")
        await db_session.commit()
        delivery = await db_session.scalar(select(NotificationDelivery).where(NotificationDelivery.event_id == row.id))
        assert delivery is not None and delivery.status == "PENDING"

        fake = _FakeChannel(DeliveryResult(ok=True, provider_message_id="9"))
        summary = await deliver_due(db_session, channel=fake)  # type: ignore[arg-type]
        assert summary["delivered"] == 1 and len(fake.sent) == 1
        await db_session.refresh(delivery)
        assert delivery.status == "DELIVERED" and delivery.provider_message_id == "9"
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_dispatcher_retry_backoff_and_dead(db_session) -> None:
    _enable_telegram()
    try:
        row = await _emit(db_session, dedup_key="t-retry-1")
        await db_session.commit()

        fake = _FakeChannel(DeliveryResult(ok=False, error="HTTP 500", retry_after_seconds=30))
        await deliver_due(db_session, channel=fake)  # type: ignore[arg-type]
        delivery = await db_session.scalar(select(NotificationDelivery).where(NotificationDelivery.event_id == row.id))
        assert delivery.status == "RETRY" and delivery.attempts == 1
        assert delivery.next_attempt_at is not None

        delivery.attempts = 5
        delivery.next_attempt_at = utc_now() - timedelta(seconds=1)
        await db_session.commit()
        await deliver_due(db_session, channel=fake)  # type: ignore[arg-type]
        await db_session.refresh(delivery)
        assert delivery.status == "DEAD"
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_deliver_event_now_returns_real_result(db_session) -> None:
    _enable_telegram()
    try:
        row = await _emit(db_session, dedup_key="t-now-1")
        await db_session.commit()
        fake = _FakeChannel(
            DeliveryResult(ok=False, error="Bad Request: chat not found", status_code=400, permanent=True)
        )
        result = await deliver_event_now(db_session, row, channel=fake)  # type: ignore[arg-type]
        assert result is not None and result.ok is False and result.status_code == 400
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_critical_repeat_once(db_session) -> None:
    _enable_telegram()
    try:
        row = await _emit(
            db_session, dedup_key="t-crit-1", severity="CRITICAL", event_type=NotificationType.KILL_SWITCH_ACTIVATED
        )
        await db_session.commit()
        fake = _FakeChannel(DeliveryResult(ok=True))
        await deliver_due(db_session, channel=fake)  # type: ignore[arg-type]
        delivery = await db_session.scalar(select(NotificationDelivery).where(NotificationDelivery.event_id == row.id))
        delivery.delivered_at = utc_now() - timedelta(minutes=6)
        await db_session.commit()
        assert await repeat_unacknowledged_criticals(db_session, channel=fake) == 1  # type: ignore[arg-type]
        assert await repeat_unacknowledged_criticals(db_session, channel=fake) == 0  # type: ignore[arg-type]
    finally:
        clear_runtime_overrides()


# --------------------------------------------------------------------------- action tokens
@pytest.mark.asyncio
async def test_action_token_single_use_and_expiry(db_session) -> None:
    _enable_telegram()
    try:
        data = await create_action_token(db_session, action="EXIT_PAPER:pos-9", user_id=USER_ID)
        await db_session.commit()
        row = await peek_action_token(db_session, data)
        assert row is not None and row.action == "EXIT_PAPER:pos-9"
        redeemed = await redeem_action_token(db_session, data)
        assert redeemed is not None
        assert await redeem_action_token(db_session, data) is None  # second use rejected

        expired = TelegramActionToken(
            token_hash="x" * 64, action="EXIT_PAPER:pos-2", expires_at=utc_now() - timedelta(seconds=1)
        )
        db_session.add(expired)
        await db_session.commit()
        assert await peek_action_token(db_session, "T:whatever") is None
    finally:
        clear_runtime_overrides()


# --------------------------------------------------------------------------- webhook
@pytest.mark.asyncio
async def test_webhook_rejects_unknown_sender(client) -> None:
    _enable_telegram()
    try:
        signed = sign_telegram_action("EXIT_PAPER:pos-1", "wh-secret")
        resp = await client.post(
            "/api/v1/notifications/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh-secret"},
            json={
                "callback_query": {
                    "id": "cb9",
                    "data": signed,
                    "from": {"id": 424242},
                    "message": {"message_id": 5, "chat": {"id": 424242}},
                }
            },
        )
        assert resp.status_code == 200
        assert resp.json()["reason"] == "SENDER_NOT_ALLOWED"
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_webhook_plain_message_ack_and_status_command(client, monkeypatch) -> None:
    _enable_telegram()
    try:
        replies: list[str] = []

        async def fake_send_text(self, chat_id: str, text: str, *, silent: bool = False):  # noqa: ANN001, ANN202
            replies.append(text)
            return DeliveryResult(ok=True)

        monkeypatch.setattr(TelegramNotificationChannel, "send_text", fake_send_text)
        resp = await client.post(
            "/api/v1/notifications/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh-secret"},
            json={"message": {"text": "hello", "from": {"id": 99999}, "chat": {"id": 99999}}},
        )
        assert resp.status_code == 200 and resp.json()["ok"] is True
        resp2 = await client.post(
            "/api/v1/notifications/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh-secret"},
            json={"message": {"text": "/status", "from": {"id": 99999}, "chat": {"id": 99999}}},
        )
        assert resp2.json()["command"] == "/status"
        assert any("AI Options Intelligence" in r for r in replies)
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_webhook_exit_idempotent_for_closed_position(client, db_session) -> None:
    _enable_telegram()
    try:
        from app.models.paper import PaperPosition

        pos = PaperPosition(
            paper_account_id=uuid.uuid4(),
            underlying_name="NIFTY",
            strategy_code="TEST",
            trading_symbol="NIFTY26000CE",
            symbol_token="999",
            side="SELL",
            quantity=65,
            average_entry_price=Decimal("100"),
            current_price=Decimal("100"),
            status="CLOSED",
        )
        db_session.add(pos)
        await db_session.commit()
        signed = sign_telegram_action(f"EXIT_PAPER:{pos.id}", "wh-secret")
        resp = await client.post(
            "/api/v1/notifications/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wh-secret"},
            json={
                "callback_query": {
                    "id": "cb10",
                    "data": signed,
                    "from": {"id": 99999},
                    "message": {"message_id": 5, "chat": {"id": 99999}},
                }
            },
        )
        assert resp.status_code == 200
        assert resp.json()["result"]["already_exited"] is True
    finally:
        clear_runtime_overrides()


# --------------------------------------------------------------------------- kill switch / risk
@pytest.mark.asyncio
async def test_kill_switch_emits_alerts(db_session) -> None:
    _enable_telegram()
    try:
        from app.risk.kill_switch import activate_kill_switch, deactivate_kill_switch

        await activate_kill_switch(db_session, user_id=USER_ID, trigger_source="MANUAL", reason="test")
        await deactivate_kill_switch(db_session, user_id=USER_ID, reason="test")
        await db_session.commit()
        types = [r.event_type for r in (await db_session.execute(select(NotificationEvent))).scalars().all()]
        assert "KILL_SWITCH_ACTIVATED" in types
        assert "KILL_SWITCH_DEACTIVATED" in types
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_daily_risk_approached_emits(db_session) -> None:
    _enable_telegram()
    try:
        from app.risk.kill_switch import record_daily_realized_pnl

        profile = RiskProfile(
            user_id=USER_ID,
            capital_inr=Decimal("100000"),
            daily_loss_limit_pct=Decimal("10"),
            weekly_loss_limit_pct=Decimal("50"),
        )
        await record_daily_realized_pnl(
            db_session,
            user_id=USER_ID,
            profile=profile,
            execution_mode="PAPER",
            realized_delta=Decimal("-9000"),
        )
        await db_session.commit()
        rows = (await db_session.execute(select(NotificationEvent))).scalars().all()
        approached = [r for r in rows if r.event_type == "DAILY_RISK_APPROACHED"]
        thresholds = sorted(r.payload["threshold"] for r in approached)
        assert thresholds == [60, 85]
    finally:
        clear_runtime_overrides()


# --------------------------------------------------------------------------- sweeper / digest / heartbeat
@pytest.mark.asyncio
async def test_approval_sweeper_reminder_and_expiry(db_session) -> None:
    _enable_telegram()
    try:
        from app.models.trading import TradeProposal

        def _proposal(expires_at) -> TradeProposal:  # noqa: ANN001
            return TradeProposal(
                user_id=USER_ID,
                strategy_version_id=uuid.uuid4(),
                underlying_name="NIFTY",
                trading_symbol="NIFTY26000CE",
                expiry_date=date(2026, 12, 22),
                strike_price=Decimal("26000"),
                option_type="CE",
                side="SELL",
                quantity=65,
                proposed_entry_price=Decimal("100"),
                stop_loss_price=Decimal("150"),
                target_price=Decimal("50"),
                max_loss_inr=Decimal("5000"),
                estimated_margin_inr=Decimal("45000"),
                reward_to_risk=Decimal("1.5"),
                data_timestamp=utc_now(),
                expires_at=expires_at,
                binding_hash="test-hash",
                status="PROPOSED",
            )

        soon = _proposal(utc_now() + timedelta(seconds=20))
        gone = _proposal(utc_now() - timedelta(seconds=5))
        db_session.add_all([soon, gone])
        await db_session.commit()

        from app.notifications.digest import sweep_approvals

        result = await sweep_approvals(db_session)
        assert result == {"reminded": 1, "expired": 1}
        await db_session.refresh(gone)
        assert gone.status == "EXPIRED"
        types = [r.event_type for r in (await db_session.execute(select(NotificationEvent))).scalars().all()]
        assert "APPROVAL_REMINDER" in types and "APPROVAL_EXPIRED" in types
        result2 = await sweep_approvals(db_session)
        assert result2 == {"reminded": 0, "expired": 0}
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_heartbeat_and_digest_dedup(db_session, monkeypatch) -> None:
    _enable_telegram()
    try:
        from app.notifications import digest as digest_mod

        db_session.add(RiskProfile(user_id=USER_ID))
        await db_session.commit()
        monkeypatch.setattr(digest_mod, "is_nse_trading_day", lambda _d: True)
        first = await digest_mod.send_session_heartbeat(db_session)
        assert first["sent"] == 1
        second = await digest_mod.send_session_heartbeat(db_session)
        assert second["sent"] == 0
        digest_result = await digest_mod.send_eod_digest(db_session)
        assert digest_result["sent"] == 1
        types = [r.event_type for r in (await db_session.execute(select(NotificationEvent))).scalars().all()]
        assert "SESSION_HEARTBEAT" in types
        assert "EOD_DIGEST" in types
        assert "TRADING_SESSION_CLOSED" in types
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_recorder_stall_alert(db_session, monkeypatch) -> None:
    """Stall alerting has ONE path: health delegates to the recorder check.

    The recorder's get_recorder_health/check_recorder_stall is the source of
    truth; the emitted event is MARKET_DATA_STALE (deduped per IST hour).
    """
    _enable_telegram()
    try:
        from datetime import date as _date

        from app.market_data import recorder as recorder_mod
        from app.models.market import Instrument, OptionChainSnapshot
        from app.models.user import User
        from app.notifications import health as health_mod

        db_session.add(
            User(
                id=USER_ID,
                email="admin@test.local",
                username="admin",
                full_name="Admin",
                password_hash="x",
                role="ADMIN",
            )
        )
        spot = Instrument(
            exchange="NSE",
            token="999001",
            trading_symbol="NIFTY",
            underlying_name="NIFTY",
            instrument_type="INDEX",
            lot_size=1,
            tick_size=Decimal("0.05"),
            is_active=True,
        )
        db_session.add(spot)
        await db_session.flush()
        # Track 2D C3/M7: stall judgement uses recorder-written rows
        # inside the 09:15-15:30 IST session. Pin "now" to 10:00 IST
        # today and seed a recorder row (build_started_ts set) 10
        # minutes earlier so the stall is real under the new filter.
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo

        _ist = ZoneInfo("Asia/Kolkata")
        _now_ist = datetime.now(_ist).replace(hour=10, minute=0, second=0, microsecond=0)
        _now_utc = _now_ist.astimezone(UTC)
        monkeypatch.setattr(recorder_mod, "utc_now", lambda: _now_utc)
        db_session.add(
            OptionChainSnapshot(
                snapshot_ts=_now_utc - timedelta(minutes=10),
                build_started_ts=_now_utc - timedelta(minutes=10),
                underlying_instrument_id=spot.id,
                underlying_name="NIFTY",
                expiry_date=_date(2026, 12, 22),
                spot_price=Decimal("24510"),
                atm_strike=Decimal("24500"),
                chain_payload={"strikes": []},
                provenance="LIVE",
            )
        )
        await db_session.commit()

        monkeypatch.setattr(recorder_mod, "is_nse_market_hours", lambda *a, **k: True)
        result = await health_mod.check_recorder_stall(db_session)
        assert result["stalled"] is True
        assert result["alert_emitted"] is True
        rows = (await db_session.execute(select(NotificationEvent))).scalars().all()
        assert any(r.event_type == "MARKET_DATA_STALE" for r in rows)
        # Second call in the same hour must dedup, not double-alert.
        again = await health_mod.check_recorder_stall(db_session)
        assert again["alert_emitted"] is False
        rows = (await db_session.execute(select(NotificationEvent))).scalars().all()
        assert sum(1 for r in rows if r.event_type == "MARKET_DATA_STALE") == 1
    finally:
        clear_runtime_overrides()


# --------------------------------------------------------------------------- secrets / runtime config
@pytest.mark.asyncio
async def test_telegram_secrets_persist_and_restore(db_session) -> None:
    _enable_telegram()
    try:
        from app.notifications.secrets_store import persist_telegram_secrets, restore_telegram_secrets

        assert await persist_telegram_secrets(db_session) is True
        await db_session.commit()
        clear_runtime_overrides()
        assert telegram_configured() is False
        # Non-secret toggles are restored from advanced_integrations at startup;
        # the vault restore must then supply the token.
        apply_runtime_overrides(telegram_enabled=True, telegram_chat_id="99999")
        assert await restore_telegram_secrets(db_session) is True
        assert telegram_configured() is True
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_runtime_toggle_takes_effect_without_restart(db_session) -> None:
    clear_runtime_overrides()
    row = await _emit(db_session, dedup_key="t-toggle-1")
    await db_session.commit()
    assert await db_session.scalar(select(NotificationDelivery).where(NotificationDelivery.event_id == row.id)) is None
    _enable_telegram()
    try:
        row2 = await _emit(db_session, dedup_key="t-toggle-2")
        await db_session.commit()
        assert (
            await db_session.scalar(select(NotificationDelivery).where(NotificationDelivery.event_id == row2.id))
            is not None
        )
    finally:
        clear_runtime_overrides()
