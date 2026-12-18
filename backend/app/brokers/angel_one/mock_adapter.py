from __future__ import annotations

import math
import re
import uuid
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.brokers.angel_one.margin import compute_expiry_day_elm_inr
from app.brokers.base import (
    BrokerAdapter,
    BrokerCandle,
    BrokerChargeEstimate,
    BrokerFunds,
    BrokerOptionGreekItem,
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerPositionItem,
    BrokerQuote,
    BrokerTradeItem,
    DepthLevel,
    InstrumentSpec,
    MarginEstimate,
    MarginLegRequest,
)
from app.core.config import DataProvenance
from app.core.time_utils import IST, to_utc, utc_now


def _next_weekday(from_date: date, target_weekday: int, *, min_offset_days: int = 1) -> date:
    """Return next occurrence of target_weekday (0=Mon, 1=Tue, 3=Thu) on/after min_offset_days."""
    days_ahead = (target_weekday - from_date.weekday()) % 7
    if days_ahead < min_offset_days:
        days_ahead += 7
    return from_date + timedelta(days=days_ahead)


def _last_weekday_of_month(year: int, month: int, target_weekday: int) -> date:
    last_day = date(year, month, monthrange(year, month)[1])
    back = (last_day.weekday() - target_weekday) % 7
    return last_day - timedelta(days=back)


def _next_monthly_expiries(from_date: date, target_weekday: int, count: int = 2) -> list[date]:
    out: list[date] = []
    y, m = from_date.year, from_date.month
    while len(out) < count:
        cand = _last_weekday_of_month(y, m, target_weekday)
        if cand > from_date:
            out.append(cand)
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return out


class MockBrokerAdapter(BrokerAdapter):
    """Deterministic simulated/offline broker adapter for paper testing and development."""

    adapter_name = "mock"

    def __init__(self, initial_cash_inr: Decimal = Decimal("50000.00")) -> None:
        self._authenticated = True
        self._cash_inr = initial_cash_inr
        self._subscribed: set[tuple[str, str]] = set()
        self._orders: dict[str, BrokerOrderStatusItem] = {}
        self._trades: list[BrokerTradeItem] = []
        self._positions: dict[str, BrokerPositionItem] = {}
        self._instruments = self._build_default_instruments()

    @staticmethod
    def _build_default_instruments() -> list[InstrumentSpec]:
        today_ist = utc_now().astimezone(IST).date()
        # Dec 2026 SEBI rules: NSE weekly/monthly on Tuesday (1); only NIFTY weekly; SENSEX BFO Thursday (3) weekly
        tue_weekly_1 = _next_weekday(today_ist, 1)
        tue_weekly_2 = tue_weekly_1 + timedelta(days=7)
        tue_monthly = _next_monthly_expiries(today_ist, 1, count=2)
        thu_weekly_1 = _next_weekday(today_ist, 3)
        thu_weekly_2 = thu_weekly_1 + timedelta(days=7)

        specs: list[InstrumentSpec] = []
        underlyings = [
            # (name, spot_exchange, fno_exchange, spot_tok, atm, lot, step, freeze, opt_expiries)
            ("NIFTY", "NSE", "NFO", "99926000", Decimal("24500"), 65, 50, 1800, [tue_weekly_1, tue_weekly_2]),
            ("BANKNIFTY", "NSE", "NFO", "99926009", Decimal("52200"), 30, 100, 900, tue_monthly),
            ("FINNIFTY", "NSE", "NFO", "99926037", Decimal("23800"), 60, 50, 1800, tue_monthly),
            ("MIDCPNIFTY", "NSE", "NFO", "99926074", Decimal("12800"), 120, 25, 2400, tue_monthly),
            ("SENSEX", "BSE", "BFO", "99919000", Decimal("81200"), 20, 100, 1000, [thu_weekly_1, thu_weekly_2]),
            ("RELIANCE", "NSE", "NFO", "2885", Decimal("1310"), 500, 20, 10000, tue_monthly),
            ("TCS", "NSE", "NFO", "11536", Decimal("4150"), 175, 50, 5000, tue_monthly),
        ]

        token_counter = 50000
        for name, spot_ex, fno_ex, spot_tok, atm, lot, step, freeze, exp_list in underlyings:
            inst_type = "EQ" if spot_ex == "NSE" and name in {"RELIANCE", "TCS"} else "INDEX"
            opt_type_code = "OPTIDX" if inst_type == "INDEX" else "OPTSTK"
            specs.append(
                InstrumentSpec(
                    exchange=spot_ex,
                    token=spot_tok,
                    trading_symbol=f"{name}-EQ" if inst_type == "EQ" else name,
                    underlying_name=name,
                    instrument_type=inst_type,
                    lot_size=1,
                    tick_size=Decimal("0.05"),
                    freeze_quantity=freeze,
                    is_eligible_fno=True,
                )
            )
            for exp in exp_list:
                exp_label = exp.strftime("%d%b%y").upper()
                for offset in range(-5, 6):
                    strike = atm + Decimal(offset * step)
                    for opt in ("CE", "PE"):
                        token_counter += 1
                        specs.append(
                            InstrumentSpec(
                                exchange=fno_ex,
                                token=str(token_counter),
                                trading_symbol=f"{name}{exp_label}{int(strike)}{opt}",
                                underlying_name=name,
                                instrument_type=opt_type_code,
                                option_type=opt,
                                expiry_date=exp,
                                strike_price=strike,
                                lot_size=lot,
                                tick_size=Decimal("0.05"),
                                freeze_quantity=freeze,
                                is_eligible_fno=True,
                            )
                        )

        for name, spot_ex, fno_ex, _spot_tok, _atm, lot, _step, freeze, exp_list in underlyings:
            token_counter += 1
            fut_exp = exp_list[0]
            fut_label = fut_exp.strftime("%d%b%y").upper()
            fut_type = "FUTSTK" if (spot_ex == "NSE" and name in {"RELIANCE", "TCS"}) else "FUTIDX"
            specs.append(
                InstrumentSpec(
                    exchange=fno_ex,
                    token=str(token_counter),
                    trading_symbol=f"{name}{fut_label}FUT",
                    underlying_name=name,
                    instrument_type=fut_type,
                    expiry_date=fut_exp,
                    lot_size=lot,
                    tick_size=Decimal("0.05"),
                    freeze_quantity=freeze,
                    is_eligible_fno=True,
                )
            )

        sector_specs = [
            ("NIFTY_IT", "99926020"),
            ("NIFTY_AUTO", "99926029"),
            ("NIFTY_PHARMA", "99926023"),
            ("NIFTY_METAL", "99926030"),
            ("NIFTY_FMCG", "99926021"),
        ]
        for sec_name, sec_tok in sector_specs:
            specs.append(
                InstrumentSpec(
                    exchange="NSE",
                    token=sec_tok,
                    trading_symbol=sec_name,
                    underlying_name=sec_name,
                    instrument_type="INDEX",
                    lot_size=1,
                    tick_size=Decimal("0.05"),
                    is_eligible_fno=False,
                )
            )

        delivery_equities = [
            ("HDFCBANK", "1333"),
            ("ICICIBANK", "4963"),
            ("INFY", "1594"),
            ("SBIN", "3045"),
            ("BHARTIARTL", "10604"),
            ("ITC", "1660"),
            ("LT", "11483"),
            ("KOTAKBANK", "1922"),
            ("AXISBANK", "5900"),
            ("BAJFINANCE", "317"),
            ("HINDUNILVR", "1394"),
            ("MARUTI", "10999"),
            ("SUNPHARMA", "3351"),
            ("TITAN", "3506"),
            ("TATAMOTORS", "3456"),
            ("NTPC", "11630"),
            ("POWERGRID", "14977"),
            ("ULTRACEMCO", "11532"),
            ("TATASTEEL", "3499"),
            ("JSWSTEEL", "11723"),
            ("ADANIPORTS", "15083"),
            ("WIPRO", "3787"),
            ("HCLTECH", "7229"),
            ("TECHM", "13538"),
            ("DRREDDY", "881"),
            ("CIPLA", "694"),
            ("M&M", "2031"),
            ("ASIANPAINT", "236"),
            ("TRENT", "1964"),
            ("BEL", "383"),
            ("HAL", "2303"),
            ("SIEMENS", "3150"),
            ("ABB", "13"),
            # Small/Mid-Cap Breakout Radar equities (is_eligible_fno=False)
            ("IRFC", "2029"),
            ("RVNL", "9552"),
            ("IRCON", "4986"),
            ("RAILTEL", "2431"),
            ("MAZDOCK", "509"),
            ("COCHINSHIP", "21508"),
            ("GRSE", "5475"),
            ("BDL", "2144"),
            ("SUZLON", "12018"),
            ("INOXWIND", "7852"),
            ("IREDA", "20261"),
            ("SJVN", "18883"),
            ("NHPC", "17400"),
            ("NBCC", "31415"),
            ("HUDCO", "20825"),
            ("CDSL", "21174"),
            ("BSE", "19585"),
            ("ANGELONE", "324"),
            ("MCX", "31181"),
            ("IEX", "220"),
            ("HINDCOPPER", "17939"),
            ("NATIONALUM", "6364"),
            ("YESBANK", "11915"),
            ("IDFCFIRSTB", "11184"),
            ("UCOBANK", "11223"),
            ("MAHABANK", "11377"),
            ("IOB", "9348"),
            ("TRIDENT", "9685"),
            ("HFCL", "21951"),
            ("DEEPAKNTR", "19943"),
        ]
        for eq_sym, eq_tok in delivery_equities:
            specs.append(
                InstrumentSpec(
                    exchange="NSE",
                    token=eq_tok,
                    trading_symbol=f"{eq_sym}-EQ",
                    underlying_name=eq_sym,
                    instrument_type="EQ",
                    lot_size=1,
                    tick_size=Decimal("0.05"),
                    is_eligible_fno=False,
                )
            )
        return specs

    def _spot_for_underlying(self, name: str) -> Decimal:
        base = {
            "NIFTY": Decimal("24525.40"),
            "BANKNIFTY": Decimal("52260.80"),
            "FINNIFTY": Decimal("23815.20"),
            "RELIANCE": Decimal("1312.50"),
            "TCS": Decimal("4155.00"),
            "HDFCBANK": Decimal("1685.00"),
            "ICICIBANK": Decimal("1280.00"),
            "INFY": Decimal("1845.00"),
            "SBIN": Decimal("830.00"),
            "AXISBANK": Decimal("1175.00"),
            "KOTAKBANK": Decimal("1790.00"),
            "BHARTIARTL": Decimal("1610.00"),
            "LT": Decimal("3620.00"),
            "ITC": Decimal("480.00"),
            "BAJFINANCE": Decimal("7120.00"),
            "HINDUNILVR": Decimal("2485.00"),
            "MARUTI": Decimal("12340.00"),
            "SUNPHARMA": Decimal("1840.00"),
            "TITAN": Decimal("3365.00"),
            "TATAMOTORS": Decimal("915.00"),
            "NTPC": Decimal("392.00"),
            "POWERGRID": Decimal("328.00"),
            "ULTRACEMCO": Decimal("11420.00"),
            "TATASTEEL": Decimal("154.00"),
            "JSWSTEEL": Decimal("965.00"),
            "ADANIPORTS": Decimal("1380.00"),
            "WIPRO": Decimal("562.00"),
            "HCLTECH": Decimal("1795.00"),
            "TECHM": Decimal("1640.00"),
            "DRREDDY": Decimal("1285.00"),
            "CIPLA": Decimal("1560.00"),
            "M&M": Decimal("2960.00"),
            "ASIANPAINT": Decimal("2790.00"),
            "TRENT": Decimal("6480.00"),
            "BEL": Decimal("308.00"),
            "HAL": Decimal("4390.00"),
            "SIEMENS": Decimal("7180.00"),
            "ABB": Decimal("7850.00"),
            "IRFC": Decimal("148.50"),
            "RVNL": Decimal("436.00"),
            "IRCON": Decimal("218.00"),
            "RAILTEL": Decimal("394.00"),
            "MAZDOCK": Decimal("2240.00"),
            "COCHINSHIP": Decimal("1560.00"),
            "GRSE": Decimal("1640.00"),
            "BDL": Decimal("1120.00"),
            "SUZLON": Decimal("62.40"),
            "INOXWIND": Decimal("188.00"),
            "IREDA": Decimal("208.00"),
            "SJVN": Decimal("112.00"),
            "NHPC": Decimal("84.50"),
            "NBCC": Decimal("96.40"),
            "HUDCO": Decimal("236.00"),
            "CDSL": Decimal("1590.00"),
            "BSE": Decimal("4480.00"),
            "ANGELONE": Decimal("2890.00"),
            "MCX": Decimal("6120.00"),
            "IEX": Decimal("178.00"),
            "HINDCOPPER": Decimal("274.00"),
            "NATIONALUM": Decimal("214.00"),
            "YESBANK": Decimal("21.40"),
            "IDFCFIRSTB": Decimal("66.80"),
            "UCOBANK": Decimal("46.50"),
            "MAHABANK": Decimal("54.80"),
            "IOB": Decimal("52.30"),
            "TRIDENT": Decimal("34.20"),
            "HFCL": Decimal("118.00"),
            "DEEPAKNTR": Decimal("2580.00"),
            "NIFTY_IT": Decimal("42950.00"),
            "NIFTY_AUTO": Decimal("23640.00"),
            "NIFTY_PHARMA": Decimal("22410.00"),
            "NIFTY_METAL": Decimal("9180.00"),
            "NIFTY_FMCG": Decimal("57420.00"),
            "MIDCPNIFTY": Decimal("12800.00"),
            "SENSEX": Decimal("81200.00"),
            "INDIA_VIX": Decimal("14.25"),
            "INDIAVIX": Decimal("14.25"),
            "INDIA VIX": Decimal("14.25"),
        }
        return base.get(name.upper(), Decimal("1000.00"))

    @staticmethod
    def _estimate_option_quote_metrics(
        spot: Decimal,
        strike: Decimal,
        option_type: str,
    ) -> tuple[Decimal, int, int]:
        intrinsic = max(Decimal("0"), spot - strike) if option_type == "CE" else max(Decimal("0"), strike - spot)
        distance = abs(spot - strike)
        atm_tv = max(Decimal("12.00"), (spot * Decimal("0.0055")).quantize(Decimal("0.05")))
        decay_scale = max(Decimal("1"), spot * Decimal("0.04"))
        decay = math.exp(-min(6.0, float(distance / decay_scale)))
        time_val = max(Decimal("4.00"), (atm_tv * Decimal(str(decay))).quantize(Decimal("0.05")))
        ltp = (intrinsic + time_val).quantize(Decimal("0.05"))
        is_near_atm = distance <= max(Decimal("20"), (spot * Decimal("0.008")).quantize(Decimal("1")))
        oi = 1_450_000 if is_near_atm else 620_000
        vol = 385_000 if is_near_atm else 110_000
        return ltp, oi, vol

    async def authenticate(self) -> bool:
        self._authenticated = True
        return True

    async def refresh_session(self) -> bool:
        self._authenticated = True
        return True

    async def get_profile(self) -> dict[str, Any]:
        return {
            "clientcode": "MOCK_PAPER_USER",
            "name": "Paper Simulation Profile",
            "exchanges": ["NSE", "NFO"],
            "provenance": DataProvenance.PAPER.value,
        }

    async def get_instruments(self) -> list[InstrumentSpec]:
        return list(self._instruments)

    async def get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote:
        now = utc_now()
        sym_upper = trading_symbol.upper()
        inst = next((i for i in self._instruments if i.token == token or i.trading_symbol == trading_symbol), None)
        oi: int | None
        if inst is None:
            opt_match = re.match(r"^([A-Z&_ -]+?)\d{2}[A-Z]{3}\d{2}(\d+(?:\.\d+)?)(CE|PE)$", sym_upper)
            fut_match = re.match(r"^([A-Z&_ -]+?)\d{2}[A-Z]{3}\d{2}FUT$", sym_upper)
            if opt_match:
                spot = self._spot_for_underlying(opt_match.group(1))
                ltp, oi, vol = self._estimate_option_quote_metrics(
                    spot,
                    Decimal(opt_match.group(2)),
                    opt_match.group(3),
                )
            elif fut_match:
                spot_base = self._spot_for_underlying(fut_match.group(1))
                ltp = (spot_base * Decimal("1.002")).quantize(Decimal("0.05"))
                oi = 1_850_000
                vol = 2_450_000
            else:
                base_sym = sym_upper[:-3] if sym_upper.endswith("-EQ") else sym_upper
                ltp = self._spot_for_underlying(base_sym)
                oi = None
                vol = 2_450_000
        elif inst.instrument_type in {"INDEX", "EQ", "FUTIDX", "FUTSTK"}:
            spot_base = self._spot_for_underlying(inst.underlying_name)
            ltp = (
                (spot_base * Decimal("1.002")).quantize(Decimal("0.05"))
                if inst.instrument_type.startswith("FUT")
                else spot_base
            )
            oi = 1_850_000 if inst.instrument_type.startswith("FUT") else None
            vol = 2_450_000
        else:
            spot = self._spot_for_underlying(inst.underlying_name)
            strike = inst.strike_price or spot
            ltp, oi, vol = self._estimate_option_quote_metrics(spot, strike, inst.option_type or "CE")

        spread = Decimal("0.50") if ltp >= Decimal("50") else Decimal("0.15")
        bid = max(Decimal("0.05"), (ltp - spread / 2).quantize(Decimal("0.05")))
        ask = (ltp + spread / 2).quantize(Decimal("0.05"))
        tick = inst.tick_size if inst else Decimal("0.05")
        bid_levels = [
            DepthLevel(
                price=max(Decimal("0.05"), (bid - tick * Decimal(i * 2)).quantize(Decimal("0.05"))),
                quantity=450 + i * 225,
                orders=3 + i * 2,
            )
            for i in range(5)
        ]
        ask_levels = [
            DepthLevel(
                price=(ask + tick * Decimal(i * 2)).quantize(Decimal("0.05")),
                quantity=525 + i * 180,
                orders=4 + i * 2,
            )
            for i in range(5)
        ]

        return BrokerQuote(
            exchange=exchange,
            token=token,
            trading_symbol=trading_symbol,
            ltp=ltp,
            open_price=(ltp * Decimal("0.985")).quantize(Decimal("0.05")),
            high_price=(ltp * Decimal("1.025")).quantize(Decimal("0.05")),
            low_price=(ltp * Decimal("0.975")).quantize(Decimal("0.05")),
            prev_close=(ltp * Decimal("0.992")).quantize(Decimal("0.05")),
            bid_price=bid,
            ask_price=ask,
            bid_qty=450,
            ask_qty=525,
            volume=vol,
            open_interest=oi,
            quote_ts_utc=now,
            provenance=DataProvenance.PAPER,
            bids=bid_levels,
            asks=ask_levels,
        )

    async def get_historical_candles(
        self,
        exchange: str,
        token: str,
        timeframe: str,
        from_dt_utc: datetime,
        to_dt_utc: datetime,
    ) -> list[BrokerCandle]:
        step_minutes = {
            "1m": 1,
            "3m": 3,
            "5m": 5,
            "15m": 15,
            "30m": 30,
            "60m": 60,
            "1D": 1440,
        }.get(timeframe, 5)
        inst = next((i for i in self._instruments if i.token == token), None)
        base_price = self._spot_for_underlying(inst.underlying_name) if inst else Decimal("24500.00")
        if inst and inst.option_type in {"CE", "PE"}:
            base_price = Decimal("145.00")

        # Vary synthetic daily/intraday trend slope & volume slightly per token for cash EQ stocks
        tok_seed = sum(ord(ch) for ch in str(token))
        is_eq_daily = bool(inst and inst.instrument_type == "EQ" and timeframe == "1D")
        drift_factor = (0.0002 + ((tok_seed % 9) - 2) * 0.00018) if is_eq_daily else 0.00025

        candles: list[BrokerCandle] = []
        cursor = to_utc(from_dt_utc)
        end = to_utc(to_dt_utc)
        idx = 0
        while cursor <= end and idx < 250:
            wave = Decimal(str(round(math.sin((idx + (tok_seed % 7)) * 0.35) * float(base_price) * 0.004, 2)))
            drift = Decimal(str(round(idx * float(base_price) * drift_factor, 2)))
            open_p = max(Decimal("1.00"), (base_price + wave + drift).quantize(Decimal("0.05")))
            close_p = max(
                Decimal("1.00"),
                (open_p + Decimal(str(round(math.cos(idx * 0.5) * float(base_price) * 0.002, 2)))).quantize(
                    Decimal("0.05")
                ),
            )
            high_p = max(open_p, close_p) + (base_price * Decimal("0.0015")).quantize(Decimal("0.05"))
            low_p = max(
                Decimal("0.05"), min(open_p, close_p) - (base_price * Decimal("0.0015")).quantize(Decimal("0.05"))
            )
            vol_spike = 2 if (is_eq_daily and idx > 150 and (tok_seed % 3 == 0)) else 1
            candles.append(
                BrokerCandle(
                    candle_ts_utc=cursor,
                    open_price=open_p,
                    high_price=high_p,
                    low_price=low_p,
                    close_price=close_p,
                    volume=(12000 + (idx % 7) * 2300) * vol_spike,
                    open_interest=500000 + idx * 1200 if inst and inst.option_type else None,
                    provenance=DataProvenance.PAPER,
                )
            )
            cursor += timedelta(minutes=step_minutes)
            idx += 1
        return candles

    async def subscribe_market_data(self, tokens: list[tuple[str, str]]) -> None:
        self._subscribed.update(tokens)

    async def unsubscribe_market_data(self, tokens: list[tuple[str, str]]) -> None:
        self._subscribed.difference_update(tokens)

    async def get_funds(self) -> BrokerFunds:
        return BrokerFunds(
            available_cash_inr=self._cash_inr,
            collateral_inr=Decimal("0.00"),
            utilized_margin_inr=Decimal("0.00"),
            net_available_inr=self._cash_inr,
            provenance=DataProvenance.PAPER,
        )

    async def get_margin(self, legs: list[MarginLegRequest]) -> MarginEstimate:
        has_buy = any(leg.side.upper() == "BUY" for leg in legs)
        has_sell = any(leg.side.upper() == "SELL" for leg in legs)
        hedged = has_buy and has_sell
        total = Decimal("0.00")
        today_ist = utc_now().astimezone(IST).date()
        enriched_legs: list[MarginLegRequest] = []
        for leg in legs:
            notional = leg.price * Decimal(leg.quantity)
            if leg.side.upper() == "BUY":
                total += notional
            elif hedged:
                # Hedged multi-leg spreads receive SPAN hedge margin reduction vs naked shorts
                total += max(Decimal("5500.00"), notional * Decimal("1.25"))
            else:
                total += max(Decimal("18000.00"), notional * Decimal("3.5"))
            inst = next(
                (i for i in self._instruments if i.token == leg.token or i.trading_symbol == leg.trading_symbol),
                None,
            )
            spot_ref = leg.spot_price
            if spot_ref is None and inst is not None:
                spot_ref = self._spot_for_underlying(inst.underlying_name)
            enriched_legs.append(
                leg.model_copy(
                    update={
                        "underlying_name": leg.underlying_name or (inst.underlying_name if inst else None),
                        "option_type": leg.option_type or (inst.option_type if inst else None),
                        "expiry_date": leg.expiry_date or (inst.expiry_date if inst else None),
                        "strike_price": leg.strike_price or (inst.strike_price if inst else None),
                        "spot_price": spot_ref,
                    }
                )
            )

        elm_addon = compute_expiry_day_elm_inr(enriched_legs, today_ist=today_ist)
        base_span = (total * Decimal("0.70")).quantize(Decimal("0.01"))
        base_exp = (total * Decimal("0.30")).quantize(Decimal("0.01"))
        final_exp = (base_exp + elm_addon).quantize(Decimal("0.01"))
        final_total = (base_span + final_exp).quantize(Decimal("0.01"))
        return MarginEstimate(
            total_margin_inr=final_total,
            span_margin_inr=base_span,
            exposure_margin_inr=final_exp,
            is_estimated=True,
            provenance=DataProvenance.ESTIMATED,
        )

    async def get_option_greeks(self, underlying_name: str, expiry_date: date) -> list[BrokerOptionGreekItem]:
        return []

    async def estimate_charges(self, order: BrokerOrderRequest) -> BrokerChargeEstimate:
        turnover = order.price * Decimal(order.quantity)
        brokerage = Decimal("20.00")
        stt = (turnover * Decimal("0.0015")).quantize(Decimal("0.01")) if order.side == "SELL" else Decimal("0.00")
        exch = (turnover * Decimal("0.0003503")).quantize(Decimal("0.01"))
        sebi = (turnover * Decimal("0.000001")).quantize(Decimal("0.01"))
        stamp = (turnover * Decimal("0.00003")).quantize(Decimal("0.01")) if order.side == "BUY" else Decimal("0.00")
        gst = ((brokerage + exch + sebi) * Decimal("0.18")).quantize(Decimal("0.01"))
        total = brokerage + stt + exch + sebi + stamp + gst
        return BrokerChargeEstimate(
            total_charges_inr=total,
            brokerage_inr=brokerage,
            stt_inr=stt,
            exchange_txn_inr=exch,
            sebi_fee_inr=sebi,
            stamp_duty_inr=stamp,
            gst_inr=gst,
            is_estimated=True,
        )

    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        order_id = f"MOCK-{uuid.uuid4().hex[:12].upper()}"
        now = utc_now()
        if order.order_type.upper() in {"STOPLOSS_LIMIT", "STOPLOSS_MARKET"} or order.variety.upper() == "STOPLOSS":
            sl_px = order.price if order.price > Decimal("0") else order.trigger_price
            item = BrokerOrderStatusItem(
                broker_order_id=order_id,
                trading_symbol=order.trading_symbol,
                symbol_token=order.symbol_token,
                side=order.side,
                order_type=order.order_type,
                quantity=order.quantity,
                filled_quantity=0,
                average_price=sl_px,
                status="TRIGGER_PENDING",
                order_tag=order.order_tag,
                updated_at_utc=now,
                raw_payload={"trigger_price": str(order.trigger_price), "variety": order.variety},
            )
            self._orders[order_id] = item
            return BrokerOrderResult(
                accepted=True,
                uncertain=False,
                broker_order_id=order_id,
                status="TRIGGER_PENDING",
                message="Mock stop-loss order resting",
            )

        fill_price = order.price if order.price > Decimal("0") else Decimal("120.00")
        item = BrokerOrderStatusItem(
            broker_order_id=order_id,
            trading_symbol=order.trading_symbol,
            symbol_token=order.symbol_token,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            filled_quantity=order.quantity,
            average_price=fill_price,
            status="COMPLETE",
            order_tag=order.order_tag,
            updated_at_utc=now,
        )
        self._orders[order_id] = item
        self._trades.append(
            BrokerTradeItem(
                broker_trade_id=f"TRD-{uuid.uuid4().hex[:10].upper()}",
                broker_order_id=order_id,
                trading_symbol=order.trading_symbol,
                side=order.side,
                quantity=order.quantity,
                fill_price=fill_price,
                executed_at_utc=now,
            )
        )
        pos_key = f"{order.exchange}:{order.symbol_token}:{order.product_type}"
        delta_qty = order.quantity if order.side.upper() == "BUY" else -order.quantity
        cur_pos = self._positions.get(pos_key)
        if cur_pos is None:
            self._positions[pos_key] = BrokerPositionItem(
                exchange=order.exchange,
                trading_symbol=order.trading_symbol,
                symbol_token=order.symbol_token,
                product_type=order.product_type,
                net_quantity=delta_qty,
                buy_avg_price=fill_price if delta_qty > 0 else Decimal("0.00"),
                sell_avg_price=fill_price if delta_qty < 0 else Decimal("0.00"),
                ltp=fill_price,
                realized_pnl_inr=Decimal("0.00"),
                unrealized_pnl_inr=Decimal("0.00"),
            )
        else:
            cur_pos.net_quantity += delta_qty
            cur_pos.ltp = fill_price
            if delta_qty > 0:
                cur_pos.buy_avg_price = fill_price
            else:
                cur_pos.sell_avg_price = fill_price
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=order_id,
            status="COMPLETE",
            message="Mock order simulated",
        )

    async def modify_order(self, broker_order_id: str, order: BrokerOrderRequest) -> BrokerOrderResult:
        existing = self._orders.get(broker_order_id)
        if not existing:
            return BrokerOrderResult(accepted=False, status="NOT_FOUND", message="Order not found")
        existing.average_price = order.price
        existing.quantity = order.quantity
        existing.updated_at_utc = utc_now()
        return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status=existing.status)

    async def cancel_order(self, broker_order_id: str, variety: str = "NORMAL") -> BrokerOrderResult:
        existing = self._orders.get(broker_order_id)
        if not existing:
            return BrokerOrderResult(accepted=False, status="NOT_FOUND", message="Order not found")
        existing.status = "CANCELLED"
        existing.updated_at_utc = utc_now()
        return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status="CANCELLED")

    async def get_order_book(self) -> list[BrokerOrderStatusItem]:
        return list(self._orders.values())

    async def get_order_status(self, broker_order_id: str) -> BrokerOrderStatusItem | None:
        item = self._orders.get(broker_order_id)
        if item is not None:
            return item
        orders = await self.get_order_book()
        return next((o for o in orders if o.broker_order_id == broker_order_id), None)

    async def get_trade_book(self) -> list[BrokerTradeItem]:
        return list(self._trades)

    async def get_positions(self) -> list[BrokerPositionItem]:
        return list(self._positions.values())
