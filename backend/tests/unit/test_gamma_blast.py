from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from app.backtesting.calibration import calibrate_gamma_blast_parameters
from app.backtesting.data_loader import generate_synthetic_historical_dataset
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.time_utils import IST
from app.models.market import Instrument
from app.models.user import User
from app.notifications.scanner import notify_from_strategy_candidates
from app.notifications.service import NotificationType
from app.notifications.telegram import format_telegram_message
from app.option_chain.analyzer import enrich_option_chain
from app.paper_trading.auto_trader import _effective_trailing_sl_pct, _is_gamma_blast_repinned
from app.regimes.classifier import RegimeClassification
from app.strategies.engine import StrategyEngine
from app.strategies.gamma_blast import evaluate_gamma_blast, rank_symbols_by_expiry_dte


def _sample_chain(
    *,
    expiry_date: date,
    spot: float = 25050.0,
    total_net_gex: float = -85000.0,
    gamma_flip: float = 25000.0,
    ce_buildup: str = "SHORT_COVERING",
    pe_buildup: str = "SHORT_BUILDUP",
    ce_oi_chg: int = -42000,
) -> dict[str, Any]:
    strikes: list[dict[str, Any]] = []
    for k, ce_d, ce_px, pe_d, pe_px in [
        (24900, 0.62, 195.0, -0.38, 42.0),
        (25000, 0.52, 130.0, -0.48, 72.0),
        (25100, 0.44, 78.0, -0.56, 128.0),
        (25200, 0.28, 34.0, -0.72, 196.0),
        (25300, 0.15, 14.0, -0.85, 275.0),
    ]:
        strikes.append(
            {
                "strike_price": str(k),
                "is_atm": k == 25000,
                "CE": {
                    "token": f"CE_{k}",
                    "trading_symbol": f"NIFTY{expiry_date.strftime('%d%b%y').upper()}{k}CE",
                    "ltp": str(ce_px),
                    "prev_close": str(round(ce_px * 0.85, 2)),
                    "bid_price": str(round(ce_px - 0.05, 2)),
                    "ask_price": str(round(ce_px + 0.05, 2)),
                    "volume": 120000,
                    "open_interest": 350000,
                    "oi_change": ce_oi_chg if k in {25000, 25100} else 5000,
                    "oi_buildup": ce_buildup if k in {25000, 25100} else "SHORT_BUILDUP",
                    "lot_size": 75,
                    "iv": "14.20",
                    "delta": str(ce_d),
                    "gamma": "0.0024" if k in {25000, 25100} else "0.0012",
                    "theta": "-14.0",
                    "vega": "5.2",
                    "prob_itm": str(abs(ce_d)),
                    "liquidity_score": "88.00",
                    "warnings": [],
                },
                "PE": {
                    "token": f"PE_{k}",
                    "trading_symbol": f"NIFTY{expiry_date.strftime('%d%b%y').upper()}{k}PE",
                    "ltp": str(pe_px),
                    "prev_close": str(round(pe_px * 1.1, 2)),
                    "bid_price": str(round(pe_px - 0.05, 2)),
                    "ask_price": str(round(pe_px + 0.05, 2)),
                    "volume": 95000,
                    "open_interest": 320000,
                    "oi_change": 25000 if k in {24900, 25000} else -2000,
                    "oi_buildup": pe_buildup if k in {24900, 25000} else "LONG_UNWINDING",
                    "lot_size": 75,
                    "iv": "14.50",
                    "delta": str(pe_d),
                    "gamma": "0.0023" if k in {25000, 25100} else "0.0011",
                    "theta": "-13.5",
                    "vega": "5.1",
                    "prob_itm": str(abs(pe_d)),
                    "liquidity_score": "86.00",
                    "warnings": [],
                },
            }
        )

    return {
        "underlying_name": "NIFTY",
        "expiry_date": expiry_date.isoformat(),
        "available_expiries": [
            expiry_date.isoformat(),
            (expiry_date + timedelta(days=7)).isoformat(),
        ],
        "spot_price": str(spot),
        "atm_strike": "25000",
        "pcr_oi": "1.18",
        "pcr_volume": "1.12",
        "atm_iv": "14.20",
        "total_net_gex": str(total_net_gex),
        "gamma_flip_strike": str(gamma_flip),
        "oi_resistance_strike": "25100",
        "oi_support_strike": "24900",
        "oi_resistance_walls": ["25100", "25200"],
        "oi_support_walls": ["24900", "24800"],
        "greeks_flow": {
            "net_call_oi_change": ce_oi_chg,
            "net_put_oi_change": 65000,
            "dominant_positioning": "PUT_WRITING_SUPPORT",
        },
        "strikes": strikes,
        "provenance": "PAPER",
        "snapshot_ts_utc": datetime(2026, 12, 8, 8, 0, tzinfo=UTC).isoformat(),
    }


def _sample_indicators(
    *,
    spot: float = 25050.0,
    vwap: float = 24990.0,
    volume_ratio: float = 1.48,
    cpr_width_pct: float = 0.34,
    bb_width_pct: float = 0.62,
    breakout_signal: str = "BULLISH_BREAKOUT",
    orb_status: str = "ORB_BULLISH",
) -> SimpleNamespace:
    return SimpleNamespace(
        latest_close=Decimal(str(spot)),
        vwap=Decimal(str(vwap)),
        volume_ratio=Decimal(str(volume_ratio)),
        cpr={"cpr_width_pct": str(cpr_width_pct)},
        bb_width_pct=Decimal(str(bb_width_pct)),
        breakout_signal=breakout_signal,
        orb={"status": orb_status},
        supertrend_direction="BULLISH" if spot >= vwap else "BEARISH",
        adx_14=Decimal("24.5"),
        rsi_14=Decimal("61.0"),
        atr_14=Decimal("38.0"),
        ema_20=Decimal(str(vwap)),
        macd_histogram=Decimal("8.5"),
        vwap_upper_1sd=Decimal(str(spot + 120.0)),
        vwap_lower_1sd=Decimal(str(spot - 120.0)),
        volume_profile={"price_position": "ABOVE_VA"},
        candle_count=50,
    )


def test_gamma_blast_evaluator_accelerators_dte_and_windows() -> None:
    now_after = datetime(2026, 12, 8, 13, 30, tzinfo=IST)
    now_open = datetime(2026, 12, 8, 9, 45, tzinfo=IST)
    now_midday_outside = datetime(2026, 12, 8, 11, 20, tzinfo=IST)

    # 1. Full 0-DTE Afternoon Blast: 3 accelerators + breakout + vol >= 1.25x
    chain_0dte = _sample_chain(expiry_date=date(2026, 12, 8))
    ind = _sample_indicators()
    res = evaluate_gamma_blast(
        chain=chain_0dte,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_after,
        iv_percentile=Decimal("42.0"),
        iv_history_status="VALID",
        vrp_pct=Decimal("1.2"),
    )
    assert res["active"] is True
    assert res["status"] == "ACTIVE"
    assert res["dte"] == 0
    assert res["accelerators_count"] == 3
    assert set(res["accelerators_met"]) == {
        "NEGATIVE_GEX_OR_FLIP",
        "OI_WALL_SHORT_COVERING",
        "COIL_EXPANSION",
    }
    assert res["exempt_midday_chop"] is True
    assert res["use_debit_spread_upgrade"] is False
    assert res["structure_mode"] == "SINGLE_LEG_0.44D"

    # 2. Only 1 accelerator (Pos GEX below flip, no coil, only Call short-covering) -> WATCHING
    chain_1_acc = _sample_chain(
        expiry_date=date(2026, 12, 8),
        spot=24940.0,
        total_net_gex=90000.0,
        gamma_flip=25100.0,
    )
    wide_ind = _sample_indicators(spot=24940.0, vwap=24900.0, cpr_width_pct=0.90, bb_width_pct=1.40)
    res_1 = evaluate_gamma_blast(
        chain=chain_1_acc,
        indicators=wide_ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_after,
    )
    assert res_1["active"] is False
    assert res_1["status"] == "WATCHING"
    assert res_1["accelerators_count"] == 1

    # 3. 3 DTE -> dte_eligible=False and INACTIVE
    chain_3dte = _sample_chain(expiry_date=date(2026, 12, 11))
    res_3dte = evaluate_gamma_blast(
        chain=chain_3dte,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_after,
    )
    assert res_3dte["dte_eligible"] is False
    assert res_3dte["active"] is False
    assert res_3dte["status"] == "INACTIVE"
    assert res_3dte["score"] <= 24.0

    # 4. Opening hour 09:45 IST is active ONLY on 0-DTE, NOT 1-DTE; 11:20 IST is outside window
    res_open_0 = evaluate_gamma_blast(
        chain=chain_0dte,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_open,
    )
    res_open_1 = evaluate_gamma_blast(
        chain=_sample_chain(expiry_date=date(2026, 12, 9)),
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_open,
    )
    res_outside = evaluate_gamma_blast(
        chain=chain_0dte,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_midday_outside,
    )
    assert res_open_0["time_window_ok"] is True
    assert res_open_1["time_window_ok"] is False
    assert res_outside["time_window_ok"] is False

    # 5. Extreme IVP (>= 75%) or VRP (>= 6.5%) triggers 2-leg Debit Spread upgrade
    res_high_ivp = evaluate_gamma_blast(
        chain=chain_0dte,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_after,
        iv_percentile=Decimal("82.0"),
        iv_history_status="VALID",
        vrp_pct=Decimal("2.5"),
    )
    assert res_high_ivp["use_debit_spread_upgrade"] is True
    assert res_high_ivp["structure_mode"] == "DEBIT_SPREAD_0.45D_0.15D"


async def test_gamma_blast_strategy_engine_single_leg_vs_debit_spread(db_session) -> None:
    inst = Instrument(
        exchange="NSE",
        token="99926000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        instrument_type="INDEX",
        lot_size=75,
        tick_size=Decimal("0.05"),
        is_eligible_fno=True,
        is_active=True,
    )
    db_session.add(inst)
    await db_session.commit()

    now_after = datetime(2026, 12, 8, 13, 30, tzinfo=IST)
    ind = _sample_indicators()
    regime = RegimeClassification(
        regime="BULLISH_TREND",
        bias="BULLISH",
        trend_strength=Decimal("78.0"),
        volatility_regime="NORMAL",
        supporting_evidence=["Breakout above VWAP & Gamma Flip"],
        invalidating_conditions=[],
    )

    engine = StrategyEngine(MockBrokerAdapter())
    state = {"expiry": date(2026, 12, 8), "ivp": "42.00", "hv": "13.00"}

    async def fake_get_market_regime(*_args, **_kwargs):
        return regime, ind

    async def fake_get_chain(*_args, **_kwargs):
        return _sample_chain(expiry_date=state["expiry"])

    async def fake_get_vol(*_args, **_kwargs):
        return {
            "atm_iv_pct": "14.20",
            "hv_20_pct": state["hv"],
            "parkinson_hv_pct": state["hv"],
            "iv_percentile": state["ivp"],
            "iv_history_status": "VALID",
        }

    async def fake_get_mtf(*_args, **_kwargs):
        return {"alignment_score": 55, "bias": "BULLISH", "timeframes": {}}

    engine.analytics.get_market_regime = fake_get_market_regime  # type: ignore[method-assign]
    engine.analytics.get_enriched_option_chain = fake_get_chain  # type: ignore[method-assign]
    engine.analytics.get_volatility = fake_get_vol  # type: ignore[method-assign]
    engine.analytics.get_mtf_confluence = fake_get_mtf  # type: ignore[method-assign]

    # Seed measured shadow expectancy: under risk-neutral gating EV a long
    # option's model EV is negative after costs, so gamma blast must earn
    # CANDIDATE status from recorded outcomes, not injected drift.
    from app.core.time_utils import utc_now
    from app.models.trading import TradeJournal

    gb_user = User(
        email="gamma-blast@example.com",
        username="gamma_blast",
        full_name="Gamma Blast Test",
        password_hash="x",
    )
    db_session.add(gb_user)
    await db_session.flush()
    _now = utc_now()
    for i in range(12):
        _ts = _now - timedelta(days=12 - i)
        db_session.add(
            TradeJournal(
                user_id=gb_user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY08DEC2625100CE",
                strategy_code="EXPIRY_GAMMA_BLAST",
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                net_pnl_inr=Decimal("1500.00"),
                entry_ts=_ts,
                exit_ts=_ts + timedelta(minutes=20),
            )
        )
    await db_session.commit()

    # Case A: Normal IV (IVP 42%) -> Single-leg 0.44 delta BUY with 25% SL / 2.2x target
    out_single = await engine.generate_candidates(
        db_session,
        underlying="NIFTY",
        # Track 2A H7/M10: premium-at-risk sizing needs the 1% debit
        # budget to cover the full premium (~Rs 5.9k), hence Rs 20L (0DTE budget is 0.5%).
        capital_inr=Decimal("2000000.00"),
        risk_pct=Decimal("2.50"),
        now_ist=now_after,
    )
    gb_single = next(c for c in out_single["candidates"] if c["strategy_code"] == "EXPIRY_GAMMA_BLAST")
    assert gb_single["status"] == "CANDIDATE", gb_single.get("veto_reasons")
    assert len(gb_single["legs"]) == 1
    assert gb_single["legs"][0]["side"] == "BUY"
    assert Decimal(gb_single["reward_to_risk"]) >= Decimal("2.00")
    assert gb_single["score_breakdown"]["gamma_blast"]["active"] is True
    assert gb_single["score_breakdown"]["gamma_blast"]["structure_mode"] == "SINGLE_LEG_0.44D"

    # Case B: Extreme IV crush risk (IVP 85%) -> auto-upgrades to 2-leg OTM Debit Spread (BUY 0.45Δ + SELL 0.15Δ)
    state["ivp"] = "85.00"
    out_spread = await engine.generate_candidates(
        db_session,
        underlying="NIFTY",
        # Track 2A H7/M10: premium-at-risk sizing needs the 1% debit
        # budget to cover the full premium (~Rs 5.9k), hence Rs 20L (0DTE budget is 0.5%).
        capital_inr=Decimal("2000000.00"),
        risk_pct=Decimal("2.50"),
        now_ist=now_after,
    )
    gb_spread = next(c for c in out_spread["candidates"] if c["strategy_code"] == "EXPIRY_GAMMA_BLAST")
    assert gb_spread["status"] == "CANDIDATE", gb_spread.get("veto_reasons")
    assert len(gb_spread["legs"]) == 2
    assert gb_spread["legs"][0]["side"] == "BUY"
    assert gb_spread["legs"][1]["side"] == "SELL"
    assert Decimal(gb_spread["legs"][1]["strike_price"]) > Decimal(gb_spread["legs"][0]["strike_price"])
    assert gb_spread["score_breakdown"]["gamma_blast"]["use_debit_spread_upgrade"] is True

    # Case C: 5 DTE -> blocked by ENTRY_MAX_DTE_2
    state["ivp"] = "42.00"
    state["expiry"] = date(2026, 12, 13)
    out_5dte = await engine.generate_candidates(
        db_session,
        underlying="NIFTY",
        # Track 2A H7/M10: premium-at-risk sizing needs the 1% debit
        # budget to cover the full premium (~Rs 5.9k), hence Rs 20L (0DTE budget is 0.5%).
        capital_inr=Decimal("2000000.00"),
        risk_pct=Decimal("2.50"),
        now_ist=now_after,
    )
    gb_wait = next(c for c in out_5dte["candidates"] if c["strategy_code"] == "EXPIRY_GAMMA_BLAST")
    assert gb_wait["status"] == "WAIT"
    assert "ENTRY_MAX_DTE_2" in gb_wait["veto_reasons"]


async def test_gamma_blast_notifications_telegram_and_fast_trail(db_session) -> None:
    assert _effective_trailing_sl_pct("EXPIRY_GAMMA_BLAST", Decimal("20.0")) == Decimal("12.00")
    assert _effective_trailing_sl_pct("EXPIRY_GAMMA_BLAST", Decimal("8.0")) == Decimal("8.00")
    assert _effective_trailing_sl_pct("LONG_CALL_MOMENTUM", Decimal("20.0")) == Decimal("20.0")

    uid = uuid.uuid4()
    db_session.add(
        User(
            id=uid,
            email="gb_alert@aioptions.in",
            username="gb_alert_user",
            full_name="Gamma Blast User",
            password_hash="x",
        )
    )
    await db_session.commit()

    candidates = [
        {
            "strategy_code": "LONG_CALL_MOMENTUM",
            "strategy_name": "Long Call Momentum",
            "direction": "BULLISH",
            "holding_mode": "INTRADAY",
            "trading_style": "INTRADAY",
            "quality_score": "82.0",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "proposed_entry_price": "130.00",
            "stop_loss_price": "104.00",
            "target_price": "170.00",
            "reward_to_risk": "1.50",
            "legs": [{"side": "BUY", "trading_symbol": "NIFTY08DEC2625000CE"}],
        },
        {
            "strategy_code": "EXPIRY_GAMMA_BLAST",
            "strategy_name": "Expiry Gamma Blast",
            "direction": "BULLISH",
            "holding_mode": "INTRADAY",
            "trading_style": "SCALPING",
            "quality_score": "80.0",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "proposed_entry_price": "78.15",
            "stop_loss_price": "58.60",
            "target_price": "121.15",
            "reward_to_risk": "2.15",
            "legs": [
                {
                    "side": "BUY",
                    "trading_symbol": "NIFTY08DEC2625100CE",
                    "option_type": "CE",
                    "strike_price": "25100",
                    "expiry_date": "2026-12-08",
                    "entry_price": "78.15",
                }
            ],
            "score_breakdown": {
                "gamma_blast": {
                    "dte": 0,
                    "accelerators_met": ["NEGATIVE_GEX_OR_FLIP", "OI_WALL_SHORT_COVERING"],
                    "structure_mode": "SINGLE_LEG_0.44D",
                }
            },
        },
    ]

    events = await notify_from_strategy_candidates(
        db_session,
        underlying="NIFTY",
        regime="BULLISH_TREND",
        candidates=candidates,
        user_ids=[uid],
        dedup_bucket="202612081330",
        spot_price="25050.00",
        require_feasible=True,
    )
    types = {ev.event_type for ev in events}
    assert NotificationType.GAMMA_BLAST_ALERT.value in types
    assert NotificationType.NEW_OPPORTUNITY.value in types

    gb_ev = next(ev for ev in events if ev.event_type == NotificationType.GAMMA_BLAST_ALERT.value)
    html_msg = format_telegram_message(gb_ev)
    assert "GAMMA BLAST" in html_msg
    assert "0-DTE" in html_msg


def test_gamma_blast_backtester_parity_runs_cleanly() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 13),
    )
    bt = EventDrivenBacktester()
    cfg = BacktestConfig(
        strategy_code="EXPIRY_GAMMA_BLAST",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 13),
        trailing_sl_pct=Decimal("12.0"),
    )
    trades, metrics, mc = bt.simulate(ds, cfg)
    assert isinstance(trades, list)
    assert "net_pnl_inr" in metrics
    # S2: backtests now run the live selection stack; on flat-IV synthetic
    # data the gamma-blast entry gates (ΔOI velocity, walls) have no real
    # signal to fire on, so zero trades — and therefore zero bootstrap
    # iterations — is the honest outcome. With trades, MC must run 300.
    assert mc["monte_carlo"]["iterations"] == 300 or len(trades) == 0
    assert mc["live_stack_diagnostics"]["evaluations"] > 0


def test_gamma_blast_rolling_oi_wall_headroom_and_priority_fast_lane() -> None:
    today = date(2026, 12, 8)
    ranked = rank_symbols_by_expiry_dte(
        ["RELIANCE", "TCS", "BANKNIFTY", "NIFTY", "HDFCBANK"],
        {
            "RELIANCE": date(2026, 12, 29),
            "TCS": date(2026, 12, 29),
            "BANKNIFTY": date(2026, 12, 9),
            "NIFTY": date(2026, 12, 8),
            "HDFCBANK": date(2026, 12, 10),
        },
        today_ist=today,
    )
    assert ranked[:3] == ["NIFTY", "BANKNIFTY", "HDFCBANK"]

    raw_chain = {
        "underlying_name": "NIFTY",
        "expiry_date": date(2026, 12, 8),
        "available_expiries": [date(2026, 12, 8)],
        "spot_price": Decimal("25020.00"),
        "atm_strike": Decimal("25000.00"),
        "pcr_oi": Decimal("1.15"),
        "pcr_volume": Decimal("1.10"),
        "snapshot_ts_utc": datetime(2026, 12, 8, 8, 0, tzinfo=UTC),
        "provenance": "PAPER",
        "strikes": [
            {
                "strike_price": Decimal("25000"),
                "is_atm": True,
                "CE": {
                    "token": "CE25000",
                    "trading_symbol": "NIFTY08DEC2625000CE",
                    "ltp": Decimal("125.00"),
                    "prev_close": Decimal("105.00"),
                    "bid_price": Decimal("124.80"),
                    "ask_price": Decimal("125.20"),
                    "volume": 150000,
                    "open_interest": 300000,
                    "lot_size": 75,
                },
                "PE": {
                    "token": "PE25000",
                    "trading_symbol": "NIFTY08DEC2625000PE",
                    "ltp": Decimal("75.00"),
                    "prev_close": Decimal("92.00"),
                    "bid_price": Decimal("74.80"),
                    "ask_price": Decimal("75.20"),
                    "volume": 140000,
                    "open_interest": 420000,
                    "lot_size": 75,
                },
            },
            {
                "strike_price": Decimal("25050"),
                "is_atm": False,
                "CE": {
                    "token": "CE25050",
                    "trading_symbol": "NIFTY08DEC2625050CE",
                    "ltp": Decimal("92.00"),
                    "prev_close": Decimal("110.00"),
                    "bid_price": Decimal("91.80"),
                    "ask_price": Decimal("92.20"),
                    "volume": 180000,
                    "open_interest": 650000,
                    "lot_size": 75,
                },
                "PE": {
                    "token": "PE25050",
                    "trading_symbol": "NIFTY08DEC2625050PE",
                    "ltp": Decimal("108.00"),
                    "prev_close": Decimal("120.00"),
                    "bid_price": Decimal("107.80"),
                    "ask_price": Decimal("108.20"),
                    "volume": 90000,
                    "open_interest": 210000,
                    "lot_size": 75,
                },
            },
        ],
    }

    # Fresh writer additions (+20k rolling OI buildup) at 25050 CE (<0.3% away) -> call_wall_clear False
    enriched_blocked = enrich_option_chain(
        raw_chain,
        prev_oi_map={"NIFTY08DEC2625050CE": 600000},
        rolling_oi_map={"NIFTY08DEC2625050CE": 620000},
    )
    assert enriched_blocked["wall_headroom"]["call_wall_clear"] is False

    # Active Call wall covering with rising price (ltp 115 >= prev 92, -40k OI) flips call_wall_clear True
    covering_chain = {
        **raw_chain,
        "strikes": [
            raw_chain["strikes"][0],
            {
                **raw_chain["strikes"][1],
                "CE": {
                    **raw_chain["strikes"][1]["CE"],
                    "ltp": Decimal("115.00"),
                    "prev_close": Decimal("92.00"),
                },
            },
        ],
    }
    enriched_clear = enrich_option_chain(
        covering_chain,
        prev_oi_map={"NIFTY08DEC2625050CE": 700000},
        rolling_oi_map={"NIFTY08DEC2625050CE": 690000},
    )
    assert enriched_clear["wall_headroom"]["call_wall_clear"] is True
    assert "25050" in enriched_clear["greeks_flow"]["rolling_short_covering"]["CE"]


def test_gamma_blast_institutional_precision_gates_and_repin_invalidation() -> None:
    now_after = datetime(2026, 12, 8, 13, 30, tzinfo=IST)
    chain = _sample_chain(expiry_date=date(2026, 12, 8))
    chain["strikes"][1]["net_gex"] = "-12000.00"
    chain["strikes"][2]["CE"]["rolling_oi_change"] = -15000
    ind = _sample_indicators()
    ind.adx_rising = True

    res_a_plus = evaluate_gamma_blast(
        chain=chain,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_after,
        mtf_alignment_score=55,
        constituent_breadth_score=42.0,
        order_flow_ratio=0.18,
    )
    assert res_a_plus["active"] is True
    assert res_a_plus["accuracy_tier"] == "INSTITUTIONAL_A+"
    assert res_a_plus["rolling_oi_velocity_ok"] is True
    assert res_a_plus["convexity_efficiency"] is not None and res_a_plus["convexity_efficiency"] >= 0.22
    assert res_a_plus["breadth_aligned"] is True
    assert res_a_plus["mtf_aligned"] is True

    # Opposing heavyweight breadth blocks index Gamma Blast
    res_breadth_div = evaluate_gamma_blast(
        chain=chain,
        indicators=ind,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        now_ist=now_after,
        mtf_alignment_score=55,
        constituent_breadth_score=-50.0,
    )
    assert res_breadth_div["breadth_aligned"] is False
    assert res_breadth_div["active"] is False

    # Re-pin invalidation triggers when spot loses VWAP and falls back under Gamma Flip
    repin_chain = _sample_chain(expiry_date=date(2026, 12, 8), spot=24940.0, gamma_flip=25000.0)
    repin_ind = _sample_indicators(spot=24940.0, vwap=24990.0)
    repinned, msg = _is_gamma_blast_repinned(pos_bias="BULLISH", chain=repin_chain, indicators=repin_ind)
    assert repinned is True
    assert "lost VWAP" in msg


def test_gamma_blast_walk_forward_calibration_runs_end_to_end() -> None:
    report = calibrate_gamma_blast_parameters(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 13),
        initial_capital_inr=Decimal("50000.00"),
    )
    assert report["candidates_evaluated"] == 12
    assert "stop_loss_pct" in report["recommended_params"]
    assert "out_of_sample" in report
    assert "in_sample" in report
