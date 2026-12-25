from __future__ import annotations

import hashlib
import hmac
import html
import secrets
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.market_session import get_nse_market_status
from app.core.time_utils import to_ist, to_utc, utc_now
from app.models.system import NotificationEvent, TelegramActionToken
from app.notifications.service import DeliveryResult, NotificationChannel

logger = get_logger(__name__)

# Telegram hard cap is 4096 chars; leave headroom for appended notes.
TELEGRAM_MAX_MESSAGE_CHARS = 4000
# Signed callback payloads (fallback path) live this long.
CALLBACK_TTL_SECONDS = 15 * 60
# One-time DB action tokens behind exit buttons live this long.
ACTION_TOKEN_TTL_SECONDS = 12 * 60 * 60

_ACRONYMS = {
    "AI",
    "ATM",
    "ATR",
    "BB",
    "CE",
    "CPR",
    "DTE",
    "EMA",
    "EQ",
    "EOD",
    "FUT",
    "GEX",
    "ITM",
    "IV",
    "IVP",
    "NSE",
    "OI",
    "ORB",
    "OTM",
    "PCR",
    "PE",
    "RSI",
    "SL",
    "VRP",
    "VWAP",
}


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=False)


def _humanize(code: Any) -> str:
    raw = str(code or "").strip()
    if not raw:
        return ""
    if "_" not in raw and " " in raw:
        return raw
    parts = [p for p in raw.replace("-", "_").split("_") if p]
    out: list[str] = []
    for p in parts:
        up = p.upper()
        out.append(up if up in _ACRONYMS else p.capitalize())
    return " ".join(out)


def _fmt_inr(val: Any, *, signed: bool = False) -> str:
    if val is None:
        return "-"
    s = str(val).strip()
    if not s or s in {"-", "None", "null"}:
        return "-"
    clean = s.lstrip("₹").replace(",", "").strip()
    try:
        dec = Decimal(clean)
    except InvalidOperation:
        return s if s.startswith("₹") else f"₹{s}"
    sign = ""
    if signed:
        sign = "+" if dec > 0 else ("-" if dec < 0 else "")
        dec = abs(dec)
    elif dec < 0:
        sign = "-"
        dec = abs(dec)
    if dec == dec.to_integral_value() and abs(dec) >= Decimal("1000"):
        return f"{sign}₹{int(dec):,}"
    return f"{sign}₹{dec:,.2f}"


def _fmt_expiry(raw: Any) -> str:
    if not raw:
        return ""
    try:
        return date.fromisoformat(str(raw)[:10]).strftime("%d %b")
    except ValueError:
        return str(raw)


def _fmt_strike(raw: Any) -> str:
    if raw is None or str(raw).strip() in {"", "None"}:
        return ""
    try:
        d = Decimal(str(raw))
        return str(int(d)) if d == d.to_integral_value() else f"{d:f}".rstrip("0").rstrip(".")
    except InvalidOperation:
        return str(raw)


def _direction_badge(direction: Any) -> tuple[str, str]:
    d = str(direction or "").upper()
    if "BULL" in d or d == "LONG" or d == "BUY":
        return "🟢", "Bullish"
    if "BEAR" in d or d == "SHORT" or d == "SELL":
        return "🔴", "Bearish"
    return "🟡", "Neutral"


def _severity_icon(severity: str, event_type: str) -> str:
    et = (event_type or "").upper()
    sev = (severity or "INFO").upper()
    if et == "GAMMA_BLAST_ALERT":
        return "⚡"
    if et == "TARGET_REACHED":
        return "🎯"
    if et == "STOP_LOSS_TRIGGERED":
        return "🛑"
    if (
        et in {"DAILY_RISK_LOCKOUT", "BROKER_DISCONNECTED", "KILL_SWITCH_ACTIVATED", "DATA_PIPELINE_STALL"}
        or sev == "CRITICAL"
    ):
        return "🚨"
    if (
        et
        in {
            "ORDER_REJECTED",
            "MARKET_DATA_STALE",
            "OPPORTUNITY_REJECTED",
            "NEAR_STOP_LOSS",
            "MARGIN_WARNING",
            "DAILY_RISK_APPROACHED",
            "APPROVAL_REMINDER",
            "APPROVAL_EXPIRED",
        }
        or sev == "WARNING"
    ):
        return "⚠️"
    if et in {"SESSION_HEARTBEAT", "BROKER_RECONNECTED", "KILL_SWITCH_DEACTIVATED"}:
        return "✅"
    if et == "EOD_DIGEST":
        return "🌇"
    if et == "POSITION_EXITED":
        return "📤"
    return "ℹ️"


def _format_legs(legs: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for leg in legs[:4]:
        side = str(leg.get("side") or "").upper()
        side_tag = "BUY" if side == "BUY" else ("SELL" if side == "SELL" else side)
        sym = str(leg.get("trading_symbol") or "").strip()
        opt = str(leg.get("option_type") or "").upper()
        strike = _fmt_strike(leg.get("strike_price"))
        exp = _fmt_expiry(leg.get("expiry_date"))
        px = _fmt_inr(leg.get("entry_price") or leg.get("fill_price"))
        if opt in {"CE", "PE"} and strike:
            label = f"{sym}" if sym else f"{strike} {opt}"
            exp_part = f" ({exp})" if exp else ""
            lines.append(f"• <b>{_esc(side_tag)}</b> <code>{_esc(label)}</code>{_esc(exp_part)} @ {_esc(px)}")
        elif sym:
            lines.append(f"• <b>{_esc(side_tag)}</b> <code>{_esc(sym)}</code> @ {_esc(px)}")
    if len(legs) > 4:
        lines.append(f"• <i>+{len(legs) - 4} more leg(s)</i>")
    return lines


def format_telegram_message(event: NotificationEvent) -> str:
    """Render an informative, clean HTML Telegram alert from a NotificationEvent."""
    payload = event.payload or {}
    dedup_key = str(event.dedup_key or "")
    event_type = str(event.event_type or "")
    sent_ist = to_ist(event.sent_at or utc_now()).strftime("%I:%M %p IST").lstrip("0")

    # 1. Connectivity Test
    if dedup_key.startswith("tg-test-"):
        return "\n".join(
            [
                f"✅ <b>{_esc(event.title)}</b>",
                "",
                _esc(event.message),
                "",
                f"🕒 <i>{_esc(sent_ist)}</i>",
            ]
        )

    # 2. Trade Setup / AI Opportunity / Gamma Blast Card
    source = str(payload.get("source") or "")
    if event_type in {"NEW_OPPORTUNITY", "GAMMA_BLAST_ALERT"} and source in {
        "strategy_engine",
        "ai_scan",
        "gamma_blast_radar",
    }:
        sym = str(payload.get("instrument") or "").upper() or "SETUP"
        strat_name = str(payload.get("strategy_name") or _humanize(payload.get("strategy_code")) or "Setup")
        dir_icon, dir_label = _direction_badge(payload.get("direction"))
        regime_raw = payload.get("market_regime") or payload.get("regime")
        regime_label = _humanize(regime_raw) if regime_raw else ""
        holding = _humanize(payload.get("holding_mode"))
        score = payload.get("score")
        confidence = payload.get("confidence")
        gb_data = payload.get("gamma_blast") or {}
        is_gamma_blast = event_type == "GAMMA_BLAST_ALERT" or payload.get("strategy_code") == "EXPIRY_GAMMA_BLAST"

        meta_parts = [dir_label]
        if regime_label:
            meta_parts.append(regime_label)
        if holding:
            meta_parts.append(holding)
        if score is not None:
            meta_parts.append(f"Score {float(score):.1f}/100")
        elif confidence is not None:
            meta_parts.append(f"Conf {int(confidence)}%")

        header = (
            f"⚡ {dir_icon} <b>GAMMA BLAST — {_esc(sym)}</b>"
            if is_gamma_blast
            else f"{dir_icon} <b>{_esc(sym)} — {_esc(strat_name)}</b>"
        )
        lines = [
            header,
            f"<i>{_esc(' · '.join(meta_parts))}</i>",
        ]
        if isinstance(gb_data, dict) and gb_data.get("accelerators_met"):
            acc_labels = ", ".join(_humanize(a) for a in (gb_data.get("accelerators_met") or []))
            dte_txt = f"{gb_data.get('dte')}-DTE" if gb_data.get("dte") is not None else ""
            struct_txt = _humanize(gb_data.get("structure_mode")) if gb_data.get("structure_mode") else ""
            gb_parts = [p for p in [dte_txt, acc_labels, struct_txt] if p]
            if gb_parts:
                lines.append(f"⚡ <b>Radar:</b> {_esc(' · '.join(gb_parts))}")

        spot = payload.get("spot_price")
        if spot:
            lines.append(f"📍 Spot: <b>{_esc(_fmt_inr(spot))}</b>")

        legs = list(payload.get("legs") or [])
        lots = payload.get("suggested_lots")
        lots_n: int | None = None
        if lots not in (None, ""):
            try:
                lots_n = int(lots)
            except (TypeError, ValueError):
                lots_n = None
        lots_txt = f" ({lots_n} Lot{'s' if lots_n != 1 else ''})" if lots_n else ""
        if legs:
            lines.append("")
            lines.append(f"<b>Contracts{_esc(lots_txt)}</b>")
            lines.extend(_format_legs(legs))

        entry_val = payload.get("proposed_entry_price")
        entry_txt = _fmt_inr(entry_val) if entry_val else str(payload.get("entry_range") or "-")
        sl_txt = _fmt_inr(payload.get("stop_loss_price"))
        tgt_txt = _fmt_inr(payload.get("target_price"))
        lines.append("")
        lines.append(
            f"🎯 Entry: <b>{_esc(entry_txt)}</b>  |  🛑 SL: <b>{_esc(sl_txt)}</b>  |  ✅ Target: <b>{_esc(tgt_txt)}</b>"
        )

        risk_bits: list[str] = []
        if payload.get("reward_to_risk") not in (None, "", "-"):
            risk_bits.append(f"⚖️ R:R {payload['reward_to_risk']}")
        if payload.get("prob_of_profit_pct") not in (None, "", "-"):
            risk_bits.append(f"PoP {float(payload['prob_of_profit_pct']):.0f}%")
        if payload.get("max_loss_per_lot_inr") not in (None, "", "-"):
            risk_bits.append(f"Max Loss {_fmt_inr(payload['max_loss_per_lot_inr'])}")
        if risk_bits:
            lines.append(_esc("  |  ".join(risk_bits)))

        cap_bits: list[str] = []
        if payload.get("estimated_margin_per_lot_inr") not in (None, "", "-"):
            cap_bits.append(f"💰 Margin: {_fmt_inr(payload['estimated_margin_per_lot_inr'])}")
        cap_ok = payload.get("capital_feasible")
        if cap_ok is True:
            cap_bits.append("✅ Within Risk Cap")
        elif cap_ok is False:
            cap_bits.append("⚠️ Exceeds Risk/Exposure Cap")
        if cap_bits:
            lines.append(_esc("  |  ".join(cap_bits)))

        src_label = "AI Multi-Agent" if source == "ai_scan" else "Strategy Engine"
        lines.append("")
        lines.append(f"🕒 <i>{_esc(sent_ist)} · {_esc(src_label)}</i>")
        return "\n".join(lines)

    # 3. Auto Exit Notification
    if payload.get("exit_reason"):
        sym = str(payload.get("instrument") or "").upper()
        strat_name = _humanize(payload.get("strategy_code"))
        exit_reason = _humanize(payload.get("exit_reason"))
        pnl_raw = payload.get("net_pnl_inr")
        pnl_icon = "🟢"
        try:
            if pnl_raw is not None and Decimal(str(pnl_raw)) < 0:
                pnl_icon = "🔴"
        except InvalidOperation:
            pass
        pnl_txt = _fmt_inr(pnl_raw, signed=True)
        lines = [f"📤 <b>Auto Exit ({_esc(exit_reason)}) — {_esc(sym)}</b>"]
        if strat_name:
            lines.append(f"<i>{_esc(strat_name)}</i>")
        lines.extend(
            [
                f"{pnl_icon} Realized P&amp;L: <b>{_esc(pnl_txt)}</b>",
                "",
                f"🕒 <i>{_esc(sent_ist)} · {_esc(payload.get('mode') or 'PAPER')}</i>",
            ]
        )
        return "\n".join(lines)

    # 4. Auto Paper Trade Executed
    if payload.get("auto_traded"):
        sym = str(payload.get("instrument") or "").upper()
        strat_name = str(payload.get("strategy_name") or _humanize(payload.get("strategy_code")) or "Setup")
        lots = payload.get("lots")
        holding = _humanize(payload.get("holding_mode"))
        score = payload.get("score")
        trail = payload.get("trailing_sl_pct")
        legs = list(payload.get("legs") or [])

        lots_label = f"{lots} Lot{'s' if lots and int(lots) != 1 else ''}" if lots else ""
        sub_parts = [p for p in [strat_name, holding, lots_label] if p]
        lines = [
            f"🚀 <b>Auto Paper Trade — {_esc(sym)}</b>",
            f"<i>{_esc(' · '.join(sub_parts))}</i>",
        ]
        if legs:
            lines.append("")
            lines.extend(_format_legs(legs))
        elif payload.get("trading_symbol"):
            px = _fmt_inr(payload.get("average_fill_price"))
            lines.append("")
            lines.append(f"• <code>{_esc(payload['trading_symbol'])}</code> @ {_esc(px)}")

        meta_bits: list[str] = []
        if score is not None:
            meta_bits.append(f"Score {float(score):.1f}%")
        if trail is not None:
            meta_bits.append(f"Trailing SL {trail}%")
        if meta_bits:
            lines.append("")
            lines.append(_esc(" · ".join(meta_bits)))

        lines.append("")
        lines.append(f"🕒 <i>{_esc(sent_ist)} · {_esc(payload.get('mode') or 'PAPER')}</i>")
        return "\n".join(lines)

    # 5. Trade approval card — everything needed to decide inside the TTL
    if event_type in {"TRADE_APPROVAL_PENDING", "APPROVAL_REMINDER"}:
        sym = str(payload.get("trading_symbol") or payload.get("instrument") or "").upper()
        strat_name = str(payload.get("strategy_name") or _humanize(payload.get("strategy_code")) or "Setup")
        side = str(payload.get("side") or "").upper()
        qty = payload.get("quantity")
        is_reminder = event_type == "APPROVAL_REMINDER"
        header = (
            f"⏰ <b>Approval expiring soon — {_esc(sym)}</b>"
            if is_reminder
            else f"🔐 <b>Approval needed — {_esc(sym)}</b>"
        )
        lines = [header, f"<i>{_esc(strat_name)}</i>"]
        trade_bits: list[str] = []
        if side:
            trade_bits.append(f"{side} {qty} qty" if qty else side)
        if payload.get("entry_price") not in (None, ""):
            trade_bits.append(f"Entry {_fmt_inr(payload['entry_price'])}")
        if trade_bits:
            lines.append(_esc("  |  ".join(trade_bits)))
        legs = list(payload.get("legs") or [])
        if legs:
            lines.extend(_format_legs(legs))
        risk_bits = []
        if payload.get("expected_value_inr") not in (None, ""):
            risk_bits.append(f"EV after costs {_fmt_inr(payload['expected_value_inr'], signed=True)}")
        if payload.get("max_loss_inr") not in (None, ""):
            risk_bits.append(f"Max loss {_fmt_inr(payload['max_loss_inr'])}")
        if payload.get("estimated_margin_inr") not in (None, ""):
            est = " (est.)" if payload.get("margin_is_estimated") else ""
            risk_bits.append(f"Margin {_fmt_inr(payload['estimated_margin_inr'])}{est}")
        if payload.get("estimated_charges_inr") not in (None, ""):
            risk_bits.append(f"Charges {_fmt_inr(payload['estimated_charges_inr'])}")
        if payload.get("reward_to_risk") not in (None, "", "-"):
            risk_bits.append(f"R:R {payload['reward_to_risk']}")
        if risk_bits:
            lines.append(_esc("  |  ".join(risk_bits)))
        sl_tgt: list[str] = []
        if payload.get("stop_loss_price") not in (None, ""):
            sl_tgt.append(f"🛑 SL {_fmt_inr(payload['stop_loss_price'])}")
        if payload.get("target_price") not in (None, ""):
            sl_tgt.append(f"✅ Target {_fmt_inr(payload['target_price'])}")
        if sl_tgt:
            lines.append(_esc("  |  ".join(sl_tgt)))
        expires_raw = payload.get("expires_at")
        if expires_raw:
            try:
                exp_dt = datetime.fromisoformat(str(expires_raw).replace("Z", "+00:00"))
                exp_ist = to_ist(exp_dt).strftime("%I:%M:%S %p IST").lstrip("0")
                remaining = int((to_utc(exp_dt) - utc_now()).total_seconds())
                ttl_txt = f" ({remaining}s left)" if remaining > 0 else " (expired)"
                lines.append(f"⏳ <b>Expires {_esc(exp_ist)}{_esc(ttl_txt)}</b>")
            except (ValueError, TypeError):
                pass
        lines.append("")
        lines.append(f"🕒 <i>{_esc(sent_ist)} · approval requires confirmation in the app</i>")
        return "\n".join(lines)

    # 6. Position exit card (paper manual/monitor exits and live fills)
    if event_type == "POSITION_EXITED":
        sym = str(payload.get("trading_symbol") or payload.get("instrument") or "").upper()
        strat_name = _humanize(payload.get("strategy_code"))
        exit_reason = _humanize(payload.get("exit_reason"))
        pnl_raw = payload.get("net_pnl_inr")
        pnl_icon = "🟢"
        try:
            if pnl_raw is not None and Decimal(str(pnl_raw)) < 0:
                pnl_icon = "🔴"
        except InvalidOperation:
            pass
        lines = [f"📤 <b>Position exited — {_esc(sym)}</b>"]
        sub = " · ".join(p for p in [strat_name, exit_reason] if p)
        if sub:
            lines.append(f"<i>{_esc(sub)}</i>")
        if payload.get("exit_price") not in (None, ""):
            lines.append(f"Exit @ <b>{_esc(_fmt_inr(payload['exit_price']))}</b>")
        lines.append(f"{pnl_icon} Realized P&amp;L: <b>{_esc(_fmt_inr(pnl_raw, signed=True))}</b>")
        lines.append("")
        lines.append(f"🕒 <i>{_esc(sent_ist)} · {_esc(payload.get('mode') or 'PAPER')}</i>")
        return "\n".join(lines)

    # 7. Default clean card for SL / Target / Order / Risk / System notifications
    icon = _severity_icon(event.severity, event_type)
    return "\n".join(
        [
            f"{icon} <b>{_esc(event.title)}</b>",
            _esc(event.message),
            "",
            f"🕒 <i>{_esc(sent_ist)}</i>",
        ]
    )


def sign_telegram_action(action_data: str, secret: str, *, ttl_seconds: int = CALLBACK_TTL_SECONDS) -> str:
    """Sign a callback payload (v2): ``v2|action|exp_epoch|nonce|full_hmac``.

    Full-strength HMAC-SHA256 (no truncation), an expiry, and a random nonce
    so a captured payload is neither forgeable nor replayable indefinitely.
    """
    exp = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(4)
    body = f"v2|{action_data}|{exp}|{nonce}"
    mac = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}|{mac}"


def verify_telegram_action(signed_data: str, secret: str) -> str | None:
    """Return the action string for a valid, unexpired v2 payload, else None."""
    if not secret or not signed_data.startswith("v2|"):
        return None
    parts = signed_data.split("|")
    if len(parts) != 5:
        return None
    _ver, action_data, exp_raw, nonce, sig = parts
    body = f"v2|{action_data}|{exp_raw}|{nonce}"
    expected = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        if int(exp_raw) < int(time.time()):
            return None
    except ValueError:
        return None
    return action_data


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def create_action_token(
    db: AsyncSession,
    *,
    action: str,
    user_id: uuid.UUID | None,
    ttl_seconds: int = ACTION_TOKEN_TTL_SECONDS,
) -> str:
    """Create a one-time callback token; returns the callback_data value."""
    raw = secrets.token_urlsafe(32)
    db.add(
        TelegramActionToken(
            token_hash=_token_hash(raw),
            action=action,
            user_id=user_id,
            expires_at=utc_now() + timedelta(seconds=ttl_seconds),
        )
    )
    await db.flush()
    return f"T:{raw}"


async def peek_action_token(db: AsyncSession, callback_data: str) -> TelegramActionToken | None:
    """Look up a one-time token without consuming it (validity check only)."""
    if not callback_data.startswith("T:"):
        return None
    raw = callback_data[2:]
    if not raw:
        return None
    row = await db.scalar(select(TelegramActionToken).where(TelegramActionToken.token_hash == _token_hash(raw)))
    if row is None or row.used_at is not None:
        return None
    if to_utc(row.expires_at) <= utc_now():
        return None
    return row


async def consume_action_token(db: AsyncSession, row: TelegramActionToken) -> None:
    row.used_at = utc_now()
    await db.flush()


async def redeem_action_token(db: AsyncSession, callback_data: str) -> TelegramActionToken | None:
    """Peek + consume in one step (kept for callers that don't gate on sender)."""
    row = await peek_action_token(db, callback_data)
    if row is None:
        return None
    await consume_action_token(db, row)
    return row


def allowed_sender_ids() -> set[str]:
    """Telegram user/chat ids allowed to use bot buttons and commands."""
    s = get_settings()
    allowed: set[str] = set()
    chat_id = (s.telegram_chat_id or "").strip()
    if chat_id:
        allowed.add(chat_id)
    for part in (s.telegram_allowed_user_ids or "").split(","):
        part = part.strip()
        if part:
            allowed.add(part)
    return allowed


def sender_is_allowed(*, from_id: Any, chat_id: Any) -> bool:
    allowed = allowed_sender_ids()
    if not allowed:
        return False
    return str(from_id or "") in allowed or str(chat_id or "") in allowed


def _is_public_https(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    return host not in {"localhost", "127.0.0.1", "::1"} and not host.endswith(".local")


def _is_lan_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1", ""}:
        return False
    if host.startswith(("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2", "172.30.", "172.31.")):
        return True
    return parsed.scheme in {"http", "https"} and "." not in host  # bare LAN hostname


def app_url(path: str) -> str | None:
    """Absolute app URL for deep links, or None when the base is unreachable
    from a phone (localhost). Public HTTPS and LAN addresses qualify."""
    base = (get_settings().frontend_base_url or "").strip().rstrip("/")
    if not base:
        return None
    url = f"{base}{path}"
    if _is_public_https(url) or _is_lan_url(url):
        return url
    return None


_DEEP_LINK_PATHS: dict[str, str] = {
    "NEW_OPPORTUNITY": "/strategy-lab",
    "GAMMA_BLAST_ALERT": "/strategy-lab",
    "STOP_LOSS_TRIGGERED": "/positions",
    "NEAR_STOP_LOSS": "/positions",
    "TARGET_REACHED": "/positions",
    "POSITION_EXITED": "/positions",
    "ORDER_ACCEPTED": "/orders",
    "ORDER_REJECTED": "/orders",
    "ORDER_PARTIALLY_FILLED": "/orders",
    "DAILY_RISK_LOCKOUT": "/risk",
    "DAILY_RISK_APPROACHED": "/risk",
    "KILL_SWITCH_ACTIVATED": "/risk",
    "KILL_SWITCH_DEACTIVATED": "/risk",
    "MARGIN_WARNING": "/risk",
    "EOD_DIGEST": "/shadow-evidence",
    "SESSION_HEARTBEAT": "/dashboard",
    "DATA_PIPELINE_STALL": "/shadow-evidence",
}


def _silent_delivery(event: NotificationEvent) -> bool:
    """Severity policy: INFO is always silent; WARNING is loud only in market
    hours; CRITICAL is always loud."""
    sev = (event.severity or "INFO").upper()
    if sev == "CRITICAL":
        return False
    if sev == "WARNING":
        return not get_nse_market_status().is_open
    return True


def _truncate(text: str) -> str:
    if len(text) <= TELEGRAM_MAX_MESSAGE_CHARS:
        return text
    return text[: TELEGRAM_MAX_MESSAGE_CHARS - 20].rstrip() + "\n<i>…truncated</i>"


def _parse_retry_after(resp: httpx.Response) -> float | None:
    try:
        data = resp.json()
        params = data.get("parameters") or {}
        val = params.get("retry_after")
        if val is not None:
            return float(val)
    except (ValueError, TypeError, AttributeError):
        pass
    header = resp.headers.get("retry-after")
    if header:
        try:
            return float(header)
        except ValueError:
            return None
    return None


_PERMANENT_ERROR_MARKERS = (
    "chat not found",
    "bot was blocked",
    "user is deactivated",
    "chat_id is empty",
    "bot can't initiate conversation",
    "peer_id_invalid",
)


class TelegramNotificationChannel(NotificationChannel):
    """Push trading alerts & one-tap Paper Exit buttons to a configured Telegram chat.

    ``send()`` performs a single bounded attempt and reports a
    :class:`DeliveryResult`; retry/backoff lives in the outbox dispatcher so
    trading paths never block on Telegram availability.
    """

    channel_name = "telegram"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=6.0, transport=self._transport)

    async def _api_call(self, method: str, body: dict[str, Any]) -> DeliveryResult:
        settings = get_settings()
        token = (settings.telegram_bot_token or "").strip()
        if not token:
            return DeliveryResult(ok=False, error="telegram bot token not configured", permanent=True)
        url = f"https://api.telegram.org/bot{token}/{method}"
        try:
            async with self._client() as client:
                resp = await client.post(url, json=body)
        except Exception as exc:
            return DeliveryResult(ok=False, error=f"network error: {exc}")
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp) or 5.0
            return DeliveryResult(
                ok=False, status_code=429, error="telegram rate limited", retry_after_seconds=retry_after
            )
        if resp.status_code >= 400:
            desc = ""
            try:
                desc = str(resp.json().get("description") or "")
            except (ValueError, TypeError, AttributeError):
                desc = resp.text[:200]
            permanent = resp.status_code in {400, 401, 403} or any(m in desc.lower() for m in _PERMANENT_ERROR_MARKERS)
            logger.warning("telegram_api_error", method=method, status=resp.status_code, body=desc[:200])
            return DeliveryResult(
                ok=False, status_code=resp.status_code, error=desc or f"HTTP {resp.status_code}", permanent=permanent
            )
        message_id: str | None = None
        try:
            result = resp.json().get("result") or {}
            if isinstance(result, dict) and result.get("message_id") is not None:
                message_id = str(result["message_id"])
        except (ValueError, TypeError, AttributeError):
            pass
        return DeliveryResult(ok=True, status_code=resp.status_code, provider_message_id=message_id)

    async def _build_reply_markup(
        self, event: NotificationEvent, db: AsyncSession | None
    ) -> tuple[dict[str, Any] | None, str]:
        settings = get_settings()
        payload = event.payload or {}
        buttons: list[dict[str, str]] = []
        extra_html_note = ""
        secret = settings.telegram_webhook_secret or settings.jwt_secret_key

        if event.event_type in {"TRADE_APPROVAL_PENDING", "APPROVAL_REMINDER"} and payload.get("proposal_id"):
            review_url = app_url(f"/approvals?proposal_id={payload['proposal_id']}&action=review")
            if review_url:
                buttons.append({"text": "🔐 Review & Approve in App", "url": review_url})
            else:
                raw_url = (
                    f"{settings.frontend_base_url.rstrip('/')}/approvals"
                    f"?proposal_id={payload['proposal_id']}&action=review"
                )
                extra_html_note = f"\n🔐 Review &amp; Approve in App: <code>{_esc(raw_url)}</code>"
        elif payload.get("paper_position_id") or payload.get("basket_id"):
            if payload.get("paper_position_id"):
                action = f"EXIT_PAPER:{payload['paper_position_id']}"
                label = "🔴 Exit Paper Position"
            else:
                action = f"EXIT_BASKET:{payload['basket_id']}"
                label = "🔴 Exit Paper Basket"
            if db is not None:
                cb = await create_action_token(db, action=action, user_id=event.user_id)
            else:
                cb = sign_telegram_action(action, secret)
            buttons.append({"text": label, "callback_data": cb})

        deep_path = _DEEP_LINK_PATHS.get(str(event.event_type or ""))
        if deep_path and not buttons:
            link = app_url(deep_path)
            if link:
                buttons.append({"text": "Open in app", "url": link})

        reply_markup = {"inline_keyboard": [buttons]} if buttons else None
        return reply_markup, extra_html_note

    async def send(self, event: NotificationEvent, db: AsyncSession | None = None) -> DeliveryResult:
        settings = get_settings()
        token = (settings.telegram_bot_token or "").strip()
        chat_id = (settings.telegram_chat_id or "").strip()
        if not (settings.telegram_enabled and token and chat_id):
            return DeliveryResult(ok=False, error="telegram not configured", permanent=True)

        reply_markup, extra_html_note = await self._build_reply_markup(event, db)
        text_body = format_telegram_message(event)
        if extra_html_note:
            text_body = f"{text_body}\n{extra_html_note}"
        text_body = _truncate(text_body)

        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text_body,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": _silent_delivery(event),
        }
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        return await self._api_call("sendMessage", body)

    async def send_text(self, chat_id: str, text: str, *, silent: bool = False) -> DeliveryResult:
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": _truncate(text),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": silent,
        }
        return await self._api_call("sendMessage", body)

    async def answer_callback_query(self, callback_query_id: str, text: str) -> DeliveryResult:
        return await self._api_call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text[:200]})

    async def retire_message_buttons(self, chat_id: str, message_id: int) -> DeliveryResult:
        return await self._api_call(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
        )

    async def register_webhook(self) -> DeliveryResult:
        settings = get_settings()
        url = (settings.telegram_webhook_url or "").strip()
        secret = (settings.telegram_webhook_secret or "").strip()
        if not url:
            return DeliveryResult(ok=False, error="telegram_webhook_url not configured", permanent=True)
        if not secret:
            return DeliveryResult(ok=False, error="telegram webhook secret not configured", permanent=True)
        return await self._api_call(
            "setWebhook",
            {
                "url": url,
                "secret_token": secret,
                "allowed_updates": ["callback_query", "message"],
                "drop_pending_updates": False,
            },
        )

    async def webhook_info(self) -> dict[str, Any]:
        settings = get_settings()
        token = (settings.telegram_bot_token or "").strip()
        if not token:
            return {"registered": False, "url": None, "error": "telegram bot token not configured"}
        try:
            async with self._client() as client:
                resp = await client.post(f"https://api.telegram.org/bot{token}/getWebhookInfo", json={})
            if resp.status_code >= 400:
                return {"registered": False, "url": None, "error": f"HTTP {resp.status_code}"}
            result = resp.json().get("result") or {}
            url = str(result.get("url") or "")
            return {
                "registered": bool(url),
                "url": url or None,
                "pending_update_count": result.get("pending_update_count"),
                "last_error_message": result.get("last_error_message"),
            }
        except Exception as exc:
            return {"registered": False, "url": None, "error": f"network error: {exc}"}
