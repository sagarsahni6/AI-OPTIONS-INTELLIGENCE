"""Chart overlays + live-market panels (Tier B/C backend).

Reuse-first: GEX/chain maths come from the enriched option chain
(``AnalyticsService`` / ``gex_visualizer``), breadth/VIX from
``intel.market_pulse``, FII/DII + events from persisted intel tables,
strike premium history from the recorder's ``OptionContractHistory``.
Missing/stale inputs stay null/UNAVAILABLE with a reason — never dressed
up as live.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter, BrokerCandle
from app.core.cache import shared_cache
from app.core.config import DataProvenance
from app.core.logging import get_logger
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.indicators.engine import aggregate_candles
from app.intel.market_pulse import NIFTY50_CONSTITUENTS, get_market_pulse
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument, InstrumentExpiry, MarketCandle, OptionChainSnapshot, OptionContractHistory
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry
from app.models.paper import PaperAccount, PaperPosition
from app.models.trading import TradeProposal
from app.option_chain.gex_visualizer import build_gex_visualizer_payload

logger = get_logger(__name__)
INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
_STALE_CHAIN_SECONDS = 300


def _f(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def _position_markers(db: AsyncSession, user_id: uuid.UUID, symbol: str) -> list[dict[str, Any]]:
    """Entry/SL/target markers from the user's paper positions + proposals.

    Option premium prices do not belong on an underlying price axis, so
    option positions mark their *strike* (label carries the premium);
    SL/target premium levels are omitted for options rather than plotted
    at a meaningless underlying price.
    """
    markers: list[dict[str, Any]] = []
    account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if account is not None:
        positions = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == account.id,
                    PaperPosition.status == "OPEN",
                    PaperPosition.underlying_name == symbol,
                )
            )
        ).all()
        for pos in positions:
            strike_match = re.search(r"(\d+(?:\.\d+)?)(CE|PE)$", pos.trading_symbol or "")
            if strike_match:
                markers.append(
                    {
                        "kind": "entry",
                        "price": float(strike_match.group(1)),
                        "label": f"{pos.trading_symbol} entry strike (premium ₹{pos.average_entry_price})",
                        "symbol": pos.trading_symbol,
                    }
                )
            else:
                markers.append(
                    {
                        "kind": "entry",
                        "price": float(pos.average_entry_price),
                        "label": f"{pos.trading_symbol} entry",
                        "symbol": pos.trading_symbol,
                    }
                )
                if pos.stop_loss_price is not None:
                    markers.append(
                        {
                            "kind": "sl",
                            "price": float(pos.stop_loss_price),
                            "label": f"{pos.trading_symbol} SL",
                            "symbol": pos.trading_symbol,
                        }
                    )
                if pos.target_price is not None:
                    markers.append(
                        {
                            "kind": "target",
                            "price": float(pos.target_price),
                            "label": f"{pos.trading_symbol} target",
                            "symbol": pos.trading_symbol,
                        }
                    )
    proposals = (
        await db.scalars(
            select(TradeProposal).where(
                TradeProposal.user_id == user_id,
                TradeProposal.status == "PROPOSED",
                TradeProposal.underlying_name == symbol,
                TradeProposal.expires_at >= utc_now(),
            )
        )
    ).all()
    for prop in proposals:
        markers.append(
            {
                "kind": "entry",
                "price": float(prop.strike_price),
                "label": f"Proposal {prop.trading_symbol} strike (entry premium ₹{prop.proposed_entry_price})",
                "symbol": prop.trading_symbol,
            }
        )
    return markers


async def _event_markers(db: AsyncSession, symbol: str) -> list[dict[str, Any]]:
    today = to_ist(utc_now()).date()
    rows = (
        await db.scalars(
            select(MarketEventEntry)
            .where(
                MarketEventEntry.is_active.is_(True),
                MarketEventEntry.event_date >= today - timedelta(days=7),
                MarketEventEntry.event_date <= today + timedelta(days=14),
            )
            .order_by(MarketEventEntry.event_date.asc())
            .limit(50)
        )
    ).all()
    markers = []
    for row in rows:
        affected = [str(s).upper() for s in (row.affected_symbols or [])]
        if affected and symbol not in affected and "NIFTY" not in affected:
            continue
        start = time(9, 15)
        if row.start_time_ist:
            try:
                hh, mm = row.start_time_ist.split(":")[:2]
                start = time(int(hh), int(mm))
            except ValueError:
                pass
        markers.append(
            {
                "time": datetime.combine(row.event_date, start, tzinfo=IST).astimezone(UTC).isoformat(),
                "label": row.title,
                "kind": _event_kind(row.category, row.title),
            }
        )
    return markers


def _event_kind(category: str, title: str) -> str:
    text = f"{category} {title}".upper()
    if "EXPIR" in text:
        return "expiry"
    if "RBI" in text or "MPC" in text:
        return "rbi"
    if "FED" in text or "FOMC" in text:
        return "fed"
    if "RESULT" in text or "EARNING" in text:
        return "results"
    return "event"


async def chart_overlays(db: AsyncSession, broker: BrokerAdapter, *, user_id: uuid.UUID, symbol: str) -> dict[str, Any]:
    sym = symbol.strip().upper()
    now = utc_now()
    base: dict[str, Any] = {
        "symbol": sym,
        "as_of": now.isoformat(),
        "stale_seconds": None,
        "stale": True,
        "provenance": "UNAVAILABLE",
        "spot_price": None,
        "oi_walls": [],
        "max_pain": None,
        "gamma_flip": None,
        "pcr_series": [],
        "ivp": None,
        "expiry": {
            "date": None,
            "is_expiry_day": False,
            "expected_move_band": None,
            "pin_zone": None,
            "cutoff_markers": [],
        },
        "position_markers": await _position_markers(db, user_id, sym),
        "event_markers": await _event_markers(db, sym),
        "options_reason": None,
    }
    if sym not in INDEX_SYMBOLS:
        base["options_reason"] = "NON_INDEX_SYMBOL: options overlays are index-only"
        return base

    try:
        chain = await AnalyticsService(broker).get_enriched_option_chain(db, sym)
    except Exception as exc:
        base["options_reason"] = f"CHAIN_UNAVAILABLE: {exc}"
        return base

    spot = _f(chain.get("spot_price"))
    base["spot_price"] = spot
    base["provenance"] = str(chain.get("provenance") or "UNAVAILABLE")
    snapshot_ts_raw = chain.get("snapshot_ts_utc")
    if snapshot_ts_raw:
        try:
            snapshot_ts = to_utc(datetime.fromisoformat(str(snapshot_ts_raw)))
            base["as_of"] = snapshot_ts.isoformat()
            base["stale_seconds"] = max(0, int((now - snapshot_ts).total_seconds()))
            base["stale"] = base["stale_seconds"] > _STALE_CHAIN_SECONDS
        except ValueError:
            pass

    # OI walls: top call/put OI strikes from the chain rows themselves.
    call_walls: list[tuple[int, float]] = []
    put_walls: list[tuple[int, float]] = []
    for row in chain.get("strikes") or []:
        strike = _f(row.get("strike_price"))
        if strike is None:
            continue
        ce_oi = int((row.get("CE") or {}).get("open_interest") or 0)
        pe_oi = int((row.get("PE") or {}).get("open_interest") or 0)
        if ce_oi > 0:
            call_walls.append((ce_oi, strike))
        if pe_oi > 0:
            put_walls.append((pe_oi, strike))
    walls = [{"strike": k, "side": "CE", "oi": oi} for oi, k in sorted(call_walls, reverse=True)[:3]]
    walls += [{"strike": k, "side": "PE", "oi": oi} for oi, k in sorted(put_walls, reverse=True)[:3]]
    base["oi_walls"] = walls
    base["max_pain"] = _f(chain.get("max_pain_strike"))

    # Gamma flip from the GEX visualizer (single GEX implementation).
    try:
        gex_payload = build_gex_visualizer_payload(chain)
        base["gamma_flip"] = _f(gex_payload.get("gamma_flip_level"))
        if base["max_pain"] is None:
            base["max_pain"] = _f((gex_payload.get("max_pain") or {}).get("strike"))
    except Exception as exc:
        logger.info("overlay_gex_unavailable", symbol=sym, error=str(exc))

    # PCR intraday series from recorded chain snapshots (today IST).
    today_start = datetime.combine(to_ist(now).date(), time(9, 0), tzinfo=IST).astimezone(UTC)
    snaps = (
        await db.scalars(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == sym,
                OptionChainSnapshot.snapshot_ts >= today_start,
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(400)
        )
    ).all()
    base["pcr_series"] = [
        {
            "time": to_utc(s.snapshot_ts).isoformat(),
            "oi_pcr": float(s.pcr_oi) if s.pcr_oi is not None else None,
            "volume_pcr": float(s.pcr_volume) if s.pcr_volume is not None else None,
        }
        for s in snaps
        if s.pcr_oi is not None or s.pcr_volume is not None
    ]

    # IV percentile (honest null when IV history is thin).
    try:
        vol = await AnalyticsService(broker).get_volatility(db, sym, preloaded_chain=chain)
        base["ivp"] = _f(vol.get("iv_percentile"))
        base["iv_history_status"] = vol.get("iv_history_status")
    except Exception:
        base["ivp"] = None

    expiry_raw = chain.get("expiry_date")
    if expiry_raw:
        expiry = date.fromisoformat(str(expiry_raw)[:10])
        is_expiry_day = expiry == to_ist(now).date()
        expected_move = _f(chain.get("expected_move_points"))
        band = [round(spot - expected_move, 2), round(spot + expected_move, 2)] if spot and expected_move else None
        pin_zone = (
            [round(base["max_pain"] * 0.998, 2), round(base["max_pain"] * 1.002, 2)] if base["max_pain"] else None
        )
        cutoff_markers = []
        if is_expiry_day:
            for label, at in (
                ("0DTE entry cutoff", time(13, 30)),
                ("Flatten", time(15, 15)),
                ("Expiry cutoff", time(15, 30)),
            ):
                cutoff_markers.append(
                    {
                        "time": datetime.combine(expiry, at, tzinfo=IST).astimezone(UTC).isoformat(),
                        "label": label,
                        "kind": "cutoff",
                    }
                )
        base["expiry"] = {
            "date": expiry.isoformat(),
            "is_expiry_day": is_expiry_day,
            "expected_move_band": band,
            "pin_zone": pin_zone,
            "pin_zone_note": "max pain ±0.2% (heuristic zone, not a traded level)",
            "cutoff_markers": cutoff_markers,
        }
    if base["stale"]:
        base["options_reason"] = f"STALE_CHAIN: snapshot {base['stale_seconds']}s old"
    return base


# ------------------------------------------------------------------- panels
async def breadth_panel(db: AsyncSession, broker: BrokerAdapter) -> dict[str, Any]:
    cached = await shared_cache.get_json("chart:breadth")
    if isinstance(cached, dict):
        return cached
    pulse = await get_market_pulse(db, broker)
    tiles = pulse.get("constituents") or []
    available = pulse.get("breadth_status") == "AVAILABLE" and len(tiles) >= 20
    payload = {
        "status": "AVAILABLE" if available else "UNAVAILABLE",
        "reason": None if available else "Fewer than 20 NIFTY50 constituents resolved from quotes",
        "as_of": utc_now().isoformat(),
        "provenance": pulse.get("breadth_provenance"),
        "stale": pulse.get("breadth_provenance") != "LIVE",
        "universe": "NIFTY50",
        "tiles": [
            {
                "symbol": t["symbol"],
                "ltp": _f(t.get("ltp")),
                "change_pct": t.get("change_pct"),
                "provenance": t.get("provenance"),
            }
            for t in tiles
        ],
        "advancers": pulse.get("advancers"),
        "decliners": pulse.get("decliners"),
        "unchanged": pulse.get("unchanged"),
        "evaluated_count": pulse.get("evaluated_count"),
        "breadth_score": pulse.get("constituent_breadth_score"),
        "breadth_bias": pulse.get("constituent_bias"),
        "refresh_seconds": 60,
    }
    await shared_cache.set_json("chart:breadth", payload, ttl_seconds=60)
    return payload


async def movers_panel(db: AsyncSession, broker: BrokerAdapter) -> dict[str, Any]:
    cached = await shared_cache.get_json("chart:movers")
    if isinstance(cached, dict):
        return cached
    mkt = MarketDataService(broker)
    await mkt.ensure_instruments_synced(db)
    quotes = await mkt.get_quotes_for_symbols(db, list(NIFTY50_CONSTITUENTS))
    rows: list[dict[str, Any]] = []
    for sym in NIFTY50_CONSTITUENTS:
        q = quotes.get(sym)
        if not q or not q.get("prev_close"):
            continue
        ltp, prev = float(q["ltp"]), float(q["prev_close"])
        if prev <= 0:
            continue
        rows.append(
            {
                "symbol": sym,
                "ltp": ltp,
                "change_pct": round((ltp - prev) / prev * 100.0, 2),
                "volume": int(q.get("volume") or 0),
                "provenance": q.get("provenance"),
                "sparkline": [],
                "volume_ratio": None,
            }
        )
    if len(rows) < 10:
        payload = {
            "status": "UNAVAILABLE",
            "reason": "Constituent quotes unavailable",
            "as_of": utc_now().isoformat(),
            "universe": "NIFTY50",
            "gainers": [],
            "losers": [],
            "volume_shockers": [],
        }
        await shared_cache.set_json("chart:movers", payload, ttl_seconds=60)
        return payload

    # Sparkline (today's recorded 5m closes) + volume vs 20d average from
    # recorded daily candles; absent history stays empty/null, not faked.
    today_start = datetime.combine(to_ist(utc_now()).date(), time(9, 15), tzinfo=IST).astimezone(UTC)
    instruments = {
        i.underlying_name: i
        for i in (
            await db.scalars(
                select(Instrument).where(
                    Instrument.underlying_name.in_([r["symbol"] for r in rows]),
                    Instrument.instrument_type == "EQ",
                    Instrument.is_active.is_(True),
                )
            )
        ).all()
    }
    for row in rows:
        inst = instruments.get(row["symbol"])
        if inst is None:
            continue
        intraday = (
            await db.scalars(
                select(MarketCandle)
                .where(
                    MarketCandle.instrument_id == inst.id,
                    MarketCandle.timeframe == "5m",
                    MarketCandle.candle_ts >= today_start,
                )
                .order_by(MarketCandle.candle_ts.asc())
                .limit(100)
            )
        ).all()
        row["sparkline"] = [float(c.close_price) for c in intraday]
        daily = (
            await db.scalars(
                select(MarketCandle)
                .where(MarketCandle.instrument_id == inst.id, MarketCandle.timeframe == "1D")
                .order_by(desc(MarketCandle.candle_ts))
                .limit(21)
            )
        ).all()
        prior_volumes = [int(c.volume or 0) for c in daily[1:] if int(c.volume or 0) > 0]
        if prior_volumes and row["volume"] > 0:
            row["volume_ratio"] = round(row["volume"] / (sum(prior_volumes) / len(prior_volumes)), 2)

    # Sparkline fallback: bounded broker fetch for the top movers only
    # when the recorder has no intraday bars yet (cached panel, 60s).
    top_by_move = sorted(rows, key=lambda r: abs(r["change_pct"]), reverse=True)[:6]
    for row in top_by_move:
        if row["sparkline"]:
            continue
        try:
            _inst, bars = await mkt.get_candles(db, row["symbol"], timeframe="5m", limit=75)
            row["sparkline"] = [float(b.close_price) for b in bars]
        except Exception:
            pass
    gainers = sorted(rows, key=lambda r: r["change_pct"], reverse=True)[:10]
    losers = sorted(rows, key=lambda r: r["change_pct"])[:10]
    shockers = sorted(
        [r for r in rows if r["volume_ratio"] is not None], key=lambda r: r["volume_ratio"], reverse=True
    )[:10]
    payload = {
        "status": "AVAILABLE",
        "as_of": utc_now().isoformat(),
        "provenance": "LIVE" if all(r["provenance"] == "LIVE" for r in rows) else "MIXED",
        "stale": not all(r["provenance"] == "LIVE" for r in rows),
        "universe": "NIFTY50",
        "gainers": gainers,
        "losers": losers,
        "volume_shockers": shockers,
        "volume_shockers_note": None if shockers else "No recorded 20d volume history for constituents yet",
        "refresh_seconds": 60,
    }
    await shared_cache.set_json("chart:movers", payload, ttl_seconds=60)
    return payload


async def vix_panel(db: AsyncSession, broker: BrokerAdapter) -> dict[str, Any]:
    cached = await shared_cache.get_json("chart:vix")
    if isinstance(cached, dict):
        return cached
    pulse = await get_market_pulse(db, broker)
    level = pulse.get("vix_level")
    regime = pulse.get("vix_regime")
    ivp = None
    try:
        vol = await AnalyticsService(broker).get_volatility(db, "NIFTY")
        ivp = _f(vol.get("iv_percentile"))
    except Exception:
        ivp = None
    lines = {
        "CALM": "India VIX calm (<14): premium selling conditions, watch for complacency spikes.",
        "NORMAL": "India VIX normal (14–18): standard premium environment.",
        "ELEVATED": "India VIX elevated (≥18): wider stops/smaller size; long premium expensive.",
        "SPIKE_ALERT": "India VIX spiking today: risk-off shock — defined risk only.",
        "UNKNOWN": "India VIX unavailable.",
    }
    payload = {
        "status": "AVAILABLE" if level is not None else "UNAVAILABLE",
        "as_of": utc_now().isoformat(),
        "level": level,
        "change_pct": pulse.get("vix_change_pct"),
        "ivp": ivp,
        "ivp_note": "NIFTY ATM IV percentile" if ivp is not None else "IV history insufficient for percentile",
        "regime": regime,
        "regime_line": lines.get(str(regime), lines["UNKNOWN"]),
        "provenance": pulse.get("vix_provenance"),
        "stale": pulse.get("vix_provenance") != "LIVE",
    }
    await shared_cache.set_json("chart:vix", payload, ttl_seconds=60)
    return payload


async def fii_dii_panel(db: AsyncSession) -> dict[str, Any]:
    row = await db.scalar(select(FiiDiiSnapshot).order_by(desc(FiiDiiSnapshot.trade_date)).limit(1))
    if row is None:
        return {"status": "UNAVAILABLE", "reason": "No FII/DII snapshot recorded", "end_of_day": True}
    return {
        "status": "AVAILABLE",
        "end_of_day": True,
        "label": "End-of-day data (NSE participant reports) — not live flow",
        "as_of_date": row.trade_date.isoformat(),
        "fii_net_cash_cr": float(row.fii_net_cash_inr),
        "dii_net_cash_cr": float(row.dii_net_cash_inr),
        "fii_index_fut_net_cr": float(row.fii_index_fut_net_inr),
        "fii_index_opt_net_cr": float(row.fii_index_opt_net_inr),
        "participant_oi": {
            "fii_idx_fut_long_contracts": row.fii_idx_fut_long_contracts,
            "fii_idx_fut_short_contracts": row.fii_idx_fut_short_contracts,
            "fii_idx_fut_net_contracts": row.fii_idx_fut_net_contracts,
            "fii_idx_opt_net_bullish_contracts": row.fii_idx_opt_net_bullish_contracts,
            "source": row.participant_oi_source,
        },
        "net_bias": row.net_bias,
        "units": "INR_CRORE",
    }


async def upcoming_events(db: AsyncSession, *, limit: int = 20) -> dict[str, Any]:
    today = to_ist(utc_now()).date()
    now = utc_now()
    events: list[dict[str, Any]] = []
    rows = (
        await db.scalars(
            select(MarketEventEntry)
            .where(MarketEventEntry.is_active.is_(True), MarketEventEntry.event_date >= today)
            .order_by(MarketEventEntry.event_date.asc())
            .limit(limit)
        )
    ).all()
    for row in rows:
        start = time(9, 15)
        if row.start_time_ist:
            try:
                hh, mm = row.start_time_ist.split(":")[:2]
                start = time(int(hh), int(mm))
            except ValueError:
                pass
        at = datetime.combine(row.event_date, start, tzinfo=IST).astimezone(UTC)
        events.append(
            {
                "title": row.title,
                "kind": _event_kind(row.category, row.title),
                "date": row.event_date.isoformat(),
                "time": at.isoformat(),
                "countdown_hours": round((at - now).total_seconds() / 3600.0, 1),
                "impact_level": row.impact_level,
                "affected_symbols": row.affected_symbols or [],
                "source": row.source,
            }
        )
    # Next index expiries from the instrument calendar (dedup vs events).
    expiry_rows = (
        await db.execute(
            select(InstrumentExpiry.underlying_name, InstrumentExpiry.expiry_date)
            .where(
                InstrumentExpiry.underlying_name.in_(["NIFTY", "BANKNIFTY"]),
                InstrumentExpiry.is_active.is_(True),
                InstrumentExpiry.expiry_date >= today,
            )
            .order_by(InstrumentExpiry.expiry_date.asc())
            .limit(6)
        )
    ).all()
    seen_expiry: set[tuple[str, str]] = set()
    for underlying, expiry_date in expiry_rows:
        key = (str(underlying), expiry_date.isoformat())
        if key in seen_expiry:
            continue
        seen_expiry.add(key)
        at = datetime.combine(expiry_date, time(15, 30), tzinfo=IST).astimezone(UTC)
        events.append(
            {
                "title": f"{underlying} expiry",
                "kind": "expiry",
                "date": expiry_date.isoformat(),
                "time": at.isoformat(),
                "countdown_hours": round((at - now).total_seconds() / 3600.0, 1),
                "impact_level": "HIGH",
                "affected_symbols": [str(underlying)],
                "source": "INSTRUMENT_CALENDAR",
            }
        )
    events.sort(key=lambda e: e["time"])
    return {"as_of": now.isoformat(), "events": events[:limit]}


# ------------------------------------------------------------------- strikes
async def strike_candles(
    db: AsyncSession,
    *,
    underlying: str,
    expiry: date,
    strike: Decimal,
    option_type: str,
    timeframe: str,
    limit: int,
) -> dict[str, Any]:
    sym = underlying.strip().upper()
    opt = option_type.strip().upper()
    rows = (
        await db.scalars(
            select(OptionContractHistory)
            .where(
                OptionContractHistory.underlying_name == sym,
                OptionContractHistory.expiry_date == expiry,
                OptionContractHistory.strike_price == strike,
                OptionContractHistory.option_type == opt,
                OptionContractHistory.timeframe == "1m",
            )
            .order_by(desc(OptionContractHistory.bar_ts))
            .limit(limit * 20 if timeframe != "1m" else limit)
        )
    ).all()
    base = {
        "underlying": sym,
        "expiry": expiry.isoformat(),
        "strike": float(strike),
        "option_type": opt,
        "timeframe": timeframe,
    }
    if not rows:
        return {
            **base,
            "status": "UNAVAILABLE",
            "reason": "NO_RECORDED_DATA for this contract",
            "candles": [],
            "provenance": "UNAVAILABLE",
        }
    bars = [
        BrokerCandle(
            candle_ts_utc=to_utc(r.bar_ts),
            open_price=r.open_price,
            high_price=r.high_price,
            low_price=r.low_price,
            close_price=r.close_price,
            volume=int(r.volume_delta if r.volume_delta is not None else r.volume or 0),
            open_interest=int(r.open_interest or 0),
            provenance=DataProvenance(r.provenance)
            if r.provenance in DataProvenance.__members__
            else DataProvenance.DELAYED,
        )
        for r in reversed(rows)
    ]
    if timeframe != "1m":
        bars = aggregate_candles(bars, timeframe)
    bars = bars[-limit:]
    sources = sorted({r.data_source for r in rows})
    return {
        **base,
        "status": "AVAILABLE",
        "provenance": bars[-1].provenance.value if bars else "UNAVAILABLE",
        "data_sources": sources,
        "bid_ask_note": "Backfilled bars have NULL bid/ask (never replaced by LTP)",
        "candles": [
            {
                "candle_ts_utc": to_utc(b.candle_ts_utc).isoformat(),
                "open_price": str(b.open_price),
                "high_price": str(b.high_price),
                "low_price": str(b.low_price),
                "close_price": str(b.close_price),
                "volume": int(b.volume or 0),
                "open_interest": b.open_interest,
                "provenance": b.provenance.value,
            }
            for b in bars
        ],
    }


async def strike_ladder(
    db: AsyncSession, broker: BrokerAdapter, *, underlying: str, expiry: date | None, radius: int = 10
) -> dict[str, Any]:
    sym = underlying.strip().upper()
    try:
        chain = await AnalyticsService(broker).get_enriched_option_chain(db, sym, expiry_date=expiry)
    except Exception as exc:
        return {"underlying": sym, "status": "UNAVAILABLE", "reason": f"CHAIN_UNAVAILABLE: {exc}", "strikes": []}
    spot = _f(chain.get("spot_price"))
    rows = []
    for row in chain.get("strikes") or []:
        strike = _f(row.get("strike_price"))
        if strike is None:
            continue

        def _leg(opt: str, row: dict[str, Any] = row) -> dict[str, Any]:
            leg = row.get(opt) or {}
            return {
                "oi": int(leg.get("open_interest") or 0),
                "oi_change": leg.get("oi_change"),
                "ltp": _f(leg.get("ltp")),
            }

        rows.append({"strike": strike, "ce": _leg("CE"), "pe": _leg("PE")})
    rows.sort(key=lambda r: r["strike"])
    if spot:
        rows.sort(key=lambda r: abs(r["strike"] - spot))
        rows = sorted(rows[: radius * 2 + 1], key=lambda r: r["strike"])
    return {
        "underlying": sym,
        "status": "AVAILABLE",
        "expiry": chain.get("expiry_date"),
        "spot_price": spot,
        "as_of": chain.get("snapshot_ts_utc") or utc_now().isoformat(),
        "provenance": chain.get("provenance"),
        "strikes": rows,
    }
