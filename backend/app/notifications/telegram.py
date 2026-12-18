from __future__ import annotations

import hashlib
import hmac
import html
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_ist, utc_now
from app.models.system import NotificationEvent
from app.notifications.service import NotificationChannel

logger = get_logger(__name__)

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
    if et in {"DAILY_RISK_LOCKOUT", "BROKER_DISCONNECTED"} or sev == "CRITICAL":
        return "🚨"
    if et in {"ORDER_REJECTED", "MARKET_DATA_STALE", "OPPORTUNITY_REJECTED"} or sev == "WARNING":
        return "⚠️"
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
            f"🎯 Entry: <b>{_esc(entry_txt)}</b>  |  "
            f"🛑 SL: <b>{_esc(sl_txt)}</b>  |  "
            f"✅ Target: <b>{_esc(tgt_txt)}</b>"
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

    # 5. Default clean card for SL / Target / Order / Risk / System notifications
    icon = _severity_icon(event.severity, event_type)
    return "\n".join(
        [
            f"{icon} <b>{_esc(event.title)}</b>",
            _esc(event.message),
            "",
            f"🕒 <i>{_esc(sent_ist)}</i>",
        ]
    )


def sign_telegram_action(action_data: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), action_data.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"{action_data}|{mac}"


def verify_telegram_action(signed_data: str, secret: str) -> str | None:
    if "|" not in signed_data or not secret:
        return None
    action_data, sig = signed_data.rsplit("|", 1)
    expected = hmac.new(secret.encode("utf-8"), action_data.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(sig, expected):
        return None
    return action_data


class TelegramNotificationChannel(NotificationChannel):
    """Push trading alerts & signed Paper Exit inline buttons to a configured Telegram chat."""

    channel_name = "telegram"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def send(self, event: NotificationEvent) -> None:
        settings = get_settings()
        token = (settings.telegram_bot_token or "").strip()
        chat_id = (settings.telegram_chat_id or "").strip()
        if not (settings.telegram_enabled and token and chat_id):
            return

        payload = event.payload or {}
        reply_markup: dict[str, Any] | None = None
        secret = settings.telegram_webhook_secret or settings.jwt_secret_key

        buttons: list[dict[str, str]] = []
        extra_html_note = ""
        if event.event_type == "TRADE_APPROVAL_PENDING" and payload.get("proposal_id"):
            review_url = (
                f"{settings.frontend_base_url.rstrip('/')}/approvals"
                f"?proposal_id={payload['proposal_id']}&action=review"
            )
            if review_url.startswith("https://") and "localhost" not in review_url and "127.0.0.1" not in review_url:
                buttons.append({"text": "🔐 Review & Approve (MFA Required)", "url": review_url})
            else:
                extra_html_note = f"\n🔐 Review &amp; Approve (MFA): <code>{_esc(review_url)}</code>"
        elif payload.get("paper_position_id"):
            cb = sign_telegram_action(f"EXIT_PAPER:{payload['paper_position_id']}", secret)
            buttons.append({"text": "🔴 Exit Paper Position", "callback_data": cb})
        elif payload.get("basket_id"):
            cb = sign_telegram_action(f"EXIT_BASKET:{payload['basket_id']}", secret)
            buttons.append({"text": "🔴 Exit Paper Basket", "callback_data": cb})
        if buttons:
            reply_markup = {"inline_keyboard": [buttons]}

        text_body = format_telegram_message(event)
        if extra_html_note:
            text_body = f"{text_body}\n{extra_html_note}"

        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text_body,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            body["reply_markup"] = reply_markup

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=6.0, transport=self._transport) as client:
                resp = await client.post(url, json=body)
                if resp.status_code >= 400:
                    logger.warning("telegram_api_error", status=resp.status_code, body=resp.text[:200])
        except Exception as exc:
            logger.warning("telegram_send_failed", error=str(exc))
