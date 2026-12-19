from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AuthenticationError
from app.core.logging import get_logger
from app.core.security import JWTManager
from app.core.time_utils import to_utc, utc_now
from app.database.redis_client import get_redis
from app.database.session import get_db_session
from app.models.user import User, UserSession

logger = get_logger(__name__)
router = APIRouter(tags=["WebSocket"])

PUBLIC_CHANNELS = {
    "market:quotes",
    "market:options",
    "ai:status",
    "system:health",
}


# M-27: every process tags its Redis broadcasts with an origin id so the
# relay can skip messages the originating process already delivered locally.
PROCESS_ORIGIN = uuid.uuid4().hex


def should_relay_ws_message(data: dict[str, Any]) -> bool:
    """False when this process originated the message (already delivered)."""
    return data.get("origin") != PROCESS_ORIGIN


@dataclass(slots=True)
class ClientSubscription:
    user_id: str
    websocket: WebSocket
    channels: set[str] = field(default_factory=set)
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=256))
    seq: int = 0
    option_underlying: str = "NIFTY"
    option_expiry: str | None = None
    session_id: str = ""
    token_exp: int = 0


def _json_safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure nested Decimal/datetime/UUID objects are serialized to JSON-safe primitives."""
    serialized = json.loads(json.dumps(payload, default=str))
    return serialized if isinstance(serialized, dict) else {"value": serialized}


class WebSocketHub:
    """Authenticated WebSocket hub with per-user channel isolation and backpressure control."""

    def __init__(self) -> None:
        self._clients: dict[WebSocket, ClientSubscription] = {}
        self._lock = asyncio.Lock()

    async def register(
        self, user_id: str, websocket: WebSocket, *, session_id: str = "", token_exp: int = 0
    ) -> ClientSubscription:
        sub = ClientSubscription(user_id=user_id, websocket=websocket, session_id=session_id, token_exp=token_exp)
        async with self._lock:
            self._clients[websocket] = sub
        return sub

    async def unregister(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients.pop(websocket, None)

    def has_subscribers(self, channel: str) -> bool:
        return any(channel in c.channels for c in self._clients.values())

    def get_subscribed_option_targets(self) -> list[tuple[str, str | None]]:
        targets: list[tuple[str, str | None]] = []
        seen: set[tuple[str, str | None]] = set()
        for c in list(self._clients.values()):
            if "market:options" not in c.channels:
                continue
            key = (c.option_underlying or "NIFTY", c.option_expiry)
            if key not in seen:
                seen.add(key)
                targets.append(key)
        return targets

    @staticmethod
    def is_channel_authorized(user_id: str, channel: str) -> bool:
        if channel in PUBLIC_CHANNELS:
            return True
        # Private channels must be scoped explicitly to user:{user_id}
        if channel.startswith("user:"):
            parts = channel.split(":", 2)
            return len(parts) >= 2 and parts[1] == user_id
        return False

    async def broadcast_local(self, channel: str, event_type: str, payload: dict[str, Any]) -> None:
        """Deliver to clients connected to THIS process only (relay path)."""
        async with self._lock:
            clients = list(self._clients.values())
        targets = [
            c
            for c in clients
            if channel in c.channels and self.is_channel_authorized(c.user_id, channel)
        ]
        if not targets:
            return
        safe_payload = _json_safe_payload(payload)
        for client in targets:
            client.seq += 1
            message = {
                "channel": channel,
                "event_type": event_type,
                "seq": client.seq,
                "ts_utc": utc_now().isoformat(),
                "payload": safe_payload,
            }
            if client.queue.full():
                # Drop oldest message under backpressure so slow consumers don't stall system
                try:
                    client.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                client.queue.put_nowait(message)
            except asyncio.QueueFull:
                pass


ws_hub = WebSocketHub()


async def _relay_to_redis(channel: str, event_type: str, payload: dict[str, Any]) -> None:
    redis = await get_redis()
    if redis is not None:
        try:
            await redis.publish(
                "ws:broadcast",
                json.dumps(
                    {"channel": channel, "event_type": event_type, "payload": payload, "origin": PROCESS_ORIGIN},
                    default=str,
                ),
            )
        except Exception:
            pass


# M-27: hub.broadcast is the single entry point: local delivery plus one
# origin-tagged Redis relay, so clients on other processes receive the
# event exactly once and this process never double-delivers its own.
async def _broadcast_with_relay(channel: str, event_type: str, payload: dict[str, Any]) -> None:
    await ws_hub.broadcast_local(channel, event_type, payload)
    await _relay_to_redis(channel, event_type, payload)


ws_hub.broadcast = _broadcast_with_relay  # type: ignore[method-assign]


async def publish_ws_event(channel: str, event_type: str, payload: dict[str, Any]) -> None:
    """Broadcast locally and relay (origin-tagged) so other processes deliver once."""
    await ws_hub.broadcast(channel, event_type, payload)


def orders_channel(user_id: Any) -> str:
    """User-scoped orders channel, mirroring ``user:{user_id}:positions``."""
    return f"user:{user_id}:orders"


async def publish_order_update(
    user_id: Any,
    *,
    order_id: Any,
    status: str,
    trading_symbol: str,
    updated_at: Any = None,
) -> None:
    """Best-effort order-status event on the user's orders channel.

    Publishing must never break a trading path: every failure is swallowed.
    Payload contract: ``{type, order_id, status, trading_symbol, updated_at}``.
    """
    try:
        if hasattr(updated_at, "isoformat"):
            ts = updated_at.isoformat()
        elif updated_at:
            ts = str(updated_at)
        else:
            ts = utc_now().isoformat()
        await publish_ws_event(
            orders_channel(user_id),
            "ORDER_UPDATE",
            {
                "type": "order_update",
                "order_id": str(order_id),
                "status": status,
                "trading_symbol": trading_symbol,
                "updated_at": ts,
            },
        )
    except Exception:
        logger.debug("order_ws_publish_failed", exc_info=True)


async def _validate_ws_session(db: AsyncSession, user_id: str, session_id: str) -> bool:
    """M-25: mirror HTTP auth checks (active user, live bound session)."""
    try:
        user_uuid = uuid.UUID(user_id)
        session_uuid = uuid.UUID(session_id)
    except (ValueError, TypeError, AttributeError):
        return False
    try:
        user = await db.scalar(select(User).where(User.id == user_uuid))
        if user is None or not user.is_active:
            return False
        sess = await db.scalar(select(UserSession).where(UserSession.id == session_uuid))
        if sess is None or sess.revoked_at is not None or sess.user_id != user_uuid:
            return False
        return to_utc(sess.expires_at) > utc_now()
    except Exception:
        return False


def _extract_ws_token(websocket: WebSocket) -> tuple[str | None, str | None]:
    """M-26: prefer Sec-WebSocket-Protocol / Authorization over query string.

    Returns (token, subprotocol_to_echo). Query-string tokens remain
    accepted for compatibility but are redacted from access logs.
    """
    proto_header = websocket.headers.get("sec-websocket-protocol", "")
    parts = [part.strip() for part in proto_header.split(",") if part.strip()]
    if len(parts) >= 2 and parts[0].lower() == "bearer":
        return parts[1], "bearer"
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:], None
    return websocket.query_params.get("token"), None


@router.websocket("/ws/v1/stream")
async def stream_endpoint(websocket: WebSocket, db: AsyncSession = Depends(get_db_session)) -> None:
    token, echo_subprotocol = _extract_ws_token(websocket)
    accepted = False
    if not token:
        # M-26: first-message auth keeps the token out of the URL/logs.
        await websocket.accept()
        accepted = True
        try:
            raw_first = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
            first_msg = json.loads(raw_first)
            if str(first_msg.get("action", "")).lower() == "auth":
                token = str(first_msg.get("token") or "") or None
        except Exception:
            token = None
        if not token:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    try:
        claims = JWTManager(get_settings()).decode_token(token, expected_type="access")
        user_id = str(claims["sub"])
        session_id = str(claims.get("sid") or "")
        token_exp = int(claims.get("exp") or 0)
    except (AuthenticationError, KeyError, TypeError, ValueError):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # M-25: validate session binding + account state at connect.
    if not session_id or not await _validate_ws_session(db, user_id, session_id):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    if not accepted:
        if echo_subprotocol:
            await websocket.accept(subprotocol=echo_subprotocol)
        else:
            await websocket.accept()
    client = await ws_hub.register(user_id, websocket, session_id=session_id, token_exp=token_exp)

    async def writer_loop() -> None:
        while True:
            try:
                msg = await client.queue.get()
            except asyncio.CancelledError:
                raise
            try:
                raw_text = json.dumps(msg, default=str)
            except (TypeError, ValueError) as exc:
                logger.warning("ws_frame_serialize_failed", error=str(exc))
                continue
            try:
                await websocket.send_text(raw_text)
            except Exception:
                break

    async def revalidate_loop() -> None:
        """M-25: terminate the socket when the session/token dies."""
        while True:
            await asyncio.sleep(60.0)
            if client.token_exp and int(utc_now().timestamp()) >= client.token_exp:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
            await db.rollback()
            if not await _validate_ws_session(db, client.user_id, client.session_id):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return

    writer_task = asyncio.create_task(writer_loop())
    revalidate_task = asyncio.create_task(revalidate_loop())
    try:
        await websocket.send_json(
            {
                "channel": "system:health",
                "event_type": "CONNECTED",
                "seq": 0,
                "ts_utc": utc_now().isoformat(),
                "payload": {"user_id": user_id},
            }
        )
        while True:
            raw_text = await websocket.receive_text()
            try:
                msg = json.loads(raw_text)
            except json.JSONDecodeError:
                await websocket.send_json({"event_type": "ERROR", "message": "Invalid JSON"})
                continue

            action = str(msg.get("action", "")).lower()
            if action == "ping":
                await websocket.send_json({"event_type": "pong", "ts_utc": utc_now().isoformat()})
            elif action == "subscribe":
                channels = msg.get("channels") or []
                accepted_channels: list[str] = []
                rejected: list[str] = []
                for ch in channels:
                    ch_str = str(ch)
                    if ws_hub.is_channel_authorized(user_id, ch_str):
                        client.channels.add(ch_str)
                        accepted_channels.append(ch_str)
                    else:
                        rejected.append(ch_str)
                await websocket.send_json(
                    {
                        "event_type": "SUBSCRIBED",
                        "accepted": accepted_channels,
                        "rejected": rejected,
                    }
                )
            elif action == "subscribe_options":
                underlying = str(msg.get("underlying") or "NIFTY").strip().upper()
                raw_expiry = msg.get("expiry_date")
                expiry_str = str(raw_expiry).strip() if raw_expiry else None
                client.option_underlying = underlying or "NIFTY"
                client.option_expiry = expiry_str or None
                client.channels.add("market:options")
                await websocket.send_json(
                    {
                        "event_type": "OPTIONS_SUBSCRIBED",
                        "underlying": client.option_underlying,
                        "expiry_date": client.option_expiry,
                    }
                )
            elif action == "unsubscribe":
                for ch in msg.get("channels") or []:
                    client.channels.discard(str(ch))
    except WebSocketDisconnect:
        pass
    finally:
        writer_task.cancel()
        revalidate_task.cancel()
        await ws_hub.unregister(websocket)
