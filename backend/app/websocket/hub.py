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
        for client in clients:
            if channel not in client.channels:
                continue
            if not self.is_channel_authorized(client.user_id, channel):
                continue
            client.seq += 1
            message = {
                "channel": channel,
                "event_type": event_type,
                "seq": client.seq,
                "ts_utc": utc_now().isoformat(),
                "payload": payload,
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
        try:
            while True:
                msg = await client.queue.get()
                await websocket.send_json(msg)
        except Exception:
            pass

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
            elif action == "unsubscribe":
                for ch in msg.get("channels") or []:
                    client.channels.discard(str(ch))
    except WebSocketDisconnect:
        pass
    finally:
        writer_task.cancel()
        await ws_hub.unregister(websocket)
