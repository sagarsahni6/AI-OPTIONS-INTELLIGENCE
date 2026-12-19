from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from app.core.config import get_settings
from app.core.exceptions import AuthenticationError
from app.core.logging import get_logger
from app.core.security import JWTManager
from app.core.time_utils import utc_now
from app.database.redis_client import get_redis

logger = get_logger(__name__)
router = APIRouter(tags=["WebSocket"])

PUBLIC_CHANNELS = {
    "market:quotes",
    "market:options",
    "ai:status",
    "system:health",
}


@dataclass(slots=True)
class ClientSubscription:
    user_id: str
    websocket: WebSocket
    channels: set[str] = field(default_factory=set)
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=256))
    seq: int = 0
    option_underlying: str = "NIFTY"
    option_expiry: str | None = None


def _json_safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure nested Decimal/datetime/UUID objects are serialized to JSON-safe primitives."""
    serialized = json.loads(json.dumps(payload, default=str))
    return serialized if isinstance(serialized, dict) else {"value": serialized}


class WebSocketHub:
    """Authenticated WebSocket hub with per-user channel isolation and backpressure control."""

    def __init__(self) -> None:
        self._clients: dict[WebSocket, ClientSubscription] = {}
        self._lock = asyncio.Lock()

    async def register(self, user_id: str, websocket: WebSocket) -> ClientSubscription:
        sub = ClientSubscription(user_id=user_id, websocket=websocket)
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

    async def broadcast(self, channel: str, event_type: str, payload: dict[str, Any]) -> None:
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


async def publish_ws_event(channel: str, event_type: str, payload: dict[str, Any]) -> None:
    """Broadcast in-process AND publish to Redis ws:broadcast so worker processes reach WS clients."""
    await ws_hub.broadcast(channel, event_type, payload)
    redis = await get_redis()
    if redis is not None:
        try:
            await redis.publish(
                "ws:broadcast",
                json.dumps({"channel": channel, "event_type": event_type, "payload": payload}, default=str),
            )
        except Exception:
            pass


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


@router.websocket("/ws/v1/stream")
async def stream_endpoint(websocket: WebSocket) -> None:
    token = websocket.query_params.get("token")
    if not token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:]
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        claims = JWTManager(get_settings()).decode_token(token, expected_type="access")
        user_id = str(claims["sub"])
    except AuthenticationError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    client = await ws_hub.register(user_id, websocket)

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

    writer_task = asyncio.create_task(writer_loop())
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
                accepted: list[str] = []
                rejected: list[str] = []
                for ch in channels:
                    ch_str = str(ch)
                    if ws_hub.is_channel_authorized(user_id, ch_str):
                        client.channels.add(ch_str)
                        accepted.append(ch_str)
                    else:
                        rejected.append(ch_str)
                await websocket.send_json(
                    {
                        "event_type": "SUBSCRIBED",
                        "accepted": accepted,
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
        await ws_hub.unregister(websocket)
