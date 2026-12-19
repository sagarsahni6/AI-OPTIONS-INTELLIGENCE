from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.ai.agents.definitions import ModelProfile
from app.ai.models.router import resolve_model_for_profile, upsert_model_profile_config
from app.ai.nim.client import NvidiaNIMClient
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.ai.schemas.analysis import AgentOutputEnvelope, AIBias
from app.backtesting.charges import calculate_trade_charges
from app.backtesting.data_loader import generate_synthetic_historical_dataset
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerCandle, DepthLevel
from app.core.config import DataProvenance
from app.indicators.engine import (
    calculate_indicators,
    compute_mtf_confluence,
    compute_order_flow_imbalance,
    compute_volume_profile,
)
from app.option_chain.analyzer import enrich_option_chain
from app.strategies.base import StrategyLegBlueprint
from app.strategies.engine import StrategyEngine
from app.strategies.registry import STRATEGY_BY_CODE
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate


def _sample_candles(n: int = 60, trend: float = 2.0) -> list[BrokerCandle]:
    start = datetime(2026, 11, 27, 3, 45, tzinfo=UTC)
    bars: list[BrokerCandle] = []
    px = 24500.0
    for i in range(n):
        open_p = px
        close_p = px + trend + (1.5 if i % 3 == 0 else -0.4)
        high_p = max(open_p, close_p) + 4.0
        low_p = min(open_p, close_p) - 3.0
        bars.append(
            BrokerCandle(
                candle_ts_utc=start + timedelta(minutes=5 * i),
                open_price=Decimal(f"{open_p:.2f}"),
                high_price=Decimal(f"{high_p:.2f}"),
                low_price=Decimal(f"{low_p:.2f}"),
                close_price=Decimal(f"{close_p:.2f}"),
                volume=10000 + i * 250,
                provenance=DataProvenance.PAPER,
            )
        )
        px = close_p
    return bars


def test_volume_profile_order_flow_and_mtf_confluence() -> None:
    bull_bars = _sample_candles(60, trend=3.0)
    vp = compute_volume_profile(bull_bars)
    assert vp["poc"] is not None
    assert float(vp["vah"]) >= float(vp["poc"]) >= float(vp["val"])

    of_buy = compute_order_flow_imbalance(
        bids=[DepthLevel(price=Decimal("100.0"), quantity=900, orders=5)],
        asks=[DepthLevel(price=Decimal("100.5"), quantity=150, orders=2)],
    )
    assert of_buy["pressure"] == "STRONG_BUY"
    assert float(of_buy["imbalance_ratio"]) > 0.35

    bundles = {
        "5m": calculate_indicators(bull_bars, timeframe="5m"),
        "15m": calculate_indicators(bull_bars, timeframe="15m"),
        "60m": calculate_indicators(bull_bars, timeframe="60m"),
    }
    mtf = compute_mtf_confluence(bundles)
    assert mtf["bias"] == "BULLISH"
    assert int(mtf["alignment_score"]) > 25


def test_option_chain_oi_buildup_and_multi_asset_charges() -> None:
    now = datetime.now(UTC)
    exp = date(2026, 12, 3)
    raw = {
        "underlying_name": "NIFTY",
        "expiry_date": exp,
        "available_expiries": [exp],
        "spot_price": Decimal("24500"),
        "atm_strike": Decimal("24500"),
        "pcr_oi": Decimal("1.10"),
        "pcr_volume": Decimal("1.05"),
        "snapshot_ts_utc": now,
        "provenance": "PAPER",
        "strikes": [
            {
                "strike_price": Decimal("24500"),
                "CE": {
                    "trading_symbol": "NIFTY03DEC2624500CE",
                    "ltp": Decimal("165.00"),
                    "prev_close": Decimal("140.00"),
                    "bid_price": Decimal("164.50"),
                    "ask_price": Decimal("165.50"),
                    "spread_pct": Decimal("0.60"),
                    "volume": 200000,
                    "open_interest": 1200000,
                    "oi_change": 150000,
                    "lot_size": 75,
                    "quote_ts_utc": now,
                    "provenance": "PAPER",
                    "warnings": [],
                },
                "PE": {
                    "trading_symbol": "NIFTY03DEC2624500PE",
                    "ltp": Decimal("110.00"),
                    "prev_close": Decimal("135.00"),
                    "bid_price": Decimal("109.50"),
                    "ask_price": Decimal("110.50"),
                    "spread_pct": Decimal("0.90"),
                    "volume": 250000,
                    "open_interest": 1600000,
                    "oi_change": 220000,
                    "lot_size": 75,
                    "quote_ts_utc": now,
                    "provenance": "PAPER",
                    "warnings": [],
                },
            }
        ],
    }
    enriched = enrich_option_chain(raw)
    ce_row = enriched["strikes"][0]["CE"]
    pe_row = enriched["strikes"][0]["PE"]
    assert ce_row["oi_buildup"] == "LONG_BUILDUP"
    assert pe_row["oi_buildup"] == "SHORT_BUILDUP"
    assert enriched["greeks_flow"]["dominant_positioning"] == "PUT_WRITING_SUPPORT"

    opt_chg = calculate_trade_charges(side="SELL", price=Decimal("100"), quantity=75, asset_class="OPTIONS")
    fut_chg = calculate_trade_charges(side="SELL", price=Decimal("24500"), quantity=75, asset_class="FUTURES")
    eq_chg = calculate_trade_charges(side="BUY", price=Decimal("1300"), quantity=10, asset_class="EQUITY")
    assert opt_chg.stt_inr != fut_chg.stt_inr
    assert eq_chg.stt_inr > Decimal("0.00")


def test_swing_equity_and_option_backtester() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 11),
    )
    bt = EventDrivenBacktester()
    cfg = BacktestConfig(
        strategy_code="EQUITY_MOMENTUM",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 11),
        holding_mode="SWING",
        asset_class="EQUITY",
    )
    trades, metrics, _ = bt.simulate(ds, cfg)
    assert metrics["total_trades"] >= 0
    assert all(t.exit_reason != "EOD_SQUAREOFF" or t.exit_ts == ds.underlying_bars[-1].candle_ts_utc for t in trades)


async def test_agent_consensus_and_nim_auto_repoint(db_session) -> None:
    orch = MultiAgentOrchestrator(broker=MockBrokerAdapter())
    outputs = {
        "strategy": AgentOutputEnvelope(
            agent_key="strategy", summary="Bull call spread favorable", bias=AIBias.BULLISH, confidence=80
        ),
        "technical": AgentOutputEnvelope(
            agent_key="technical", summary="EMA9 > EMA20 > VWAP", bias=AIBias.BULLISH, confidence=75
        ),
        "options_chain": AgentOutputEnvelope(
            agent_key="options_chain", summary="Put writing support", bias=AIBias.BULLISH, confidence=70
        ),
        "greeks_volatility": AgentOutputEnvelope(
            agent_key="greeks_volatility", summary="IV moderate", bias=AIBias.NEUTRAL, confidence=55
        ),
        "scalping": AgentOutputEnvelope(agent_key="scalping", summary="VWAP hold", bias=AIBias.BULLISH, confidence=68),
        "macro_regime": AgentOutputEnvelope(
            agent_key="macro_regime", summary="Stable macro", bias=AIBias.NEUTRAL, confidence=50
        ),
        "risk": AgentOutputEnvelope(agent_key="risk", summary="Within budget", bias=AIBias.NEUTRAL, confidence=60),
    }
    bias_enum, consensus = orch._compute_agent_consensus(outputs, {"regime": {"bias": "NEUTRAL"}})
    assert bias_enum == AIBias.BULLISH
    assert consensus["weighted_score"] > 12.0

    # Configure stale/missing NIM model and simulate sync_nim_models auto-repoint
    await upsert_model_profile_config(
        db_session, profile=ModelProfile.PRIMARY_REASONING, model_id="stale/missing-model"
    )
    await db_session.commit()

    class _MockNIM(NvidiaNIMClient):
        async def list_models(self):
            return [
                {"id": "meta/llama-3.3-70b-instruct", "owned_by": "meta"},
                {"id": "qwen/qwen2.5-72b-instruct", "owned_by": "qwen"},
            ]

    orch.nim_client = _MockNIM(orch.settings)
    items = await orch.sync_nim_models(db_session)
    assert any(m["model_id"] == "meta/llama-3.3-70b-instruct" for m in items)
    new_model, _, _ = await resolve_model_for_profile(db_session, ModelProfile.PRIMARY_REASONING, orch.settings)
    assert new_model == "meta/llama-3.3-70b-instruct"
    _ = uuid.uuid4()


def test_vrp_crush_only_vetoes_single_leg_option_buys() -> None:
    exp = date(2026, 12, 10)
    ce_long = StrategyLegBlueprint(
        token="1001",
        trading_symbol="NIFTY10DEC2624500CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("24500"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("180.00"),
        bid_price=Decimal("179.50"),
        ask_price=Decimal("180.50"),
        liquidity_score=Decimal("85.00"),
        delta=Decimal("0.52"),
        prob_itm=Decimal("0.52"),
    )
    ce_short = StrategyLegBlueprint(
        token="1002",
        trading_symbol="NIFTY10DEC2624700CE",
        option_type="CE",
        side="SELL",
        strike_price=Decimal("24700"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("95.00"),
        bid_price=Decimal("94.50"),
        ask_price=Decimal("95.50"),
        liquidity_score=Decimal("85.00"),
        delta=Decimal("0.30"),
        prob_itm=Decimal("0.30"),
    )
    fut_leg = StrategyLegBlueprint(
        token="2001",
        trading_symbol="NIFTY10DEC26FUT",
        option_type="FUT",
        side="BUY",
        strike_price=Decimal("0"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("24550.00"),
        bid_price=Decimal("24548.00"),
        ask_price=Decimal("24552.00"),
        liquidity_score=Decimal("90.00"),
        delta=Decimal("1.00"),
        prob_itm=Decimal("0.52"),
    )
    high_vrp_ctx = QuantEdgeContext(
        spot_price=Decimal("24525"),
        iv_percentile=Decimal("82.0"),
        iv_history_status="VALID",
        parkinson_hv_pct=Decimal("10.0"),
        adx_14=Decimal("28.0"),
        supertrend_direction="BULLISH",
        expected_value_inr=Decimal("1200.00"),
        prob_of_profit_pct=Decimal("55.00"),
        risk_budget_inr=Decimal("10000.00"),
    )

    single_leg_res = score_strategy_candidate(
        spec=STRATEGY_BY_CODE["LONG_CALL_MOMENTUM"],
        market_regime="BULLISH_TREND",
        legs=[ce_long],
        reward_to_risk=Decimal("1.80"),
        atm_iv_pct=Decimal("18.50"),
        hv_20_pct=Decimal("10.00"),
        direction="BULLISH",
        quant_context=high_vrp_ctx,
    )
    spread_res = score_strategy_candidate(
        spec=STRATEGY_BY_CODE["BULL_CALL_SPREAD"],
        market_regime="BULLISH_TREND",
        legs=[ce_long, ce_short],
        reward_to_risk=Decimal("1.60"),
        atm_iv_pct=Decimal("18.50"),
        hv_20_pct=Decimal("10.00"),
        direction="BULLISH",
        quant_context=high_vrp_ctx,
    )
    fut_res = score_strategy_candidate(
        spec=STRATEGY_BY_CODE["FUTURES_MOMENTUM"],
        market_regime="BULLISH_TREND",
        legs=[fut_leg],
        reward_to_risk=Decimal("1.60"),
        atm_iv_pct=Decimal("18.50"),
        hv_20_pct=Decimal("10.00"),
        direction="BULLISH",
        quant_context=high_vrp_ctx,
    )

    assert "EXTREME_IV_CRUSH_RISK" in single_leg_res.breakdown["veto_reasons"]
    assert "EXTREME_IV_CRUSH_RISK" not in spread_res.breakdown["veto_reasons"]
    assert "HIGH_IVP_DEBIT_CRUSH_RISK" not in spread_res.breakdown["veto_reasons"]
    assert "EXTREME_IV_CRUSH_RISK" not in fut_res.breakdown["veto_reasons"]


def test_pop_for_iron_butterfly_zero_dte_and_oi_wall_spread() -> None:
    exp = date(2026, 12, 10)
    sp = StrategyLegBlueprint(
        token="1",
        trading_symbol="NIFTY10DEC2624500PE",
        option_type="PE",
        side="SELL",
        strike_price=Decimal("24500"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("120.00"),
        bid_price=Decimal("119.00"),
        ask_price=Decimal("121.00"),
        liquidity_score=Decimal("85.00"),
        prob_itm=Decimal("0.48"),
    )
    sc = StrategyLegBlueprint(
        token="2",
        trading_symbol="NIFTY10DEC2624500CE",
        option_type="CE",
        side="SELL",
        strike_price=Decimal("24500"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("130.00"),
        bid_price=Decimal("129.00"),
        ask_price=Decimal("131.00"),
        liquidity_score=Decimal("85.00"),
        prob_itm=Decimal("0.52"),
    )
    lp = StrategyLegBlueprint(
        token="3",
        trading_symbol="NIFTY10DEC2624200PE",
        option_type="PE",
        side="BUY",
        strike_price=Decimal("24200"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("25.00"),
        bid_price=Decimal("24.00"),
        ask_price=Decimal("26.00"),
        liquidity_score=Decimal("85.00"),
        prob_itm=Decimal("0.16"),
    )
    lc = StrategyLegBlueprint(
        token="4",
        trading_symbol="NIFTY10DEC2624800CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("24800"),
        expiry_date=exp,
        lot_size=75,
        lots=1,
        entry_price=Decimal("28.00"),
        bid_price=Decimal("27.00"),
        ask_price=Decimal("29.00"),
        liquidity_score=Decimal("85.00"),
        prob_itm=Decimal("0.17"),
    )

    from app.analytics.payoff import OptionLegSpec

    def _payoff(legs):
        return [
            OptionLegSpec(
                option_type=leg.option_type,
                side=leg.side,
                strike=leg.strike_price,
                premium=leg.entry_price,
                quantity=leg.lot_size * leg.lots,
            )
            for leg in legs
        ]

    pop_kwargs = {
        "spot_price": Decimal("24500"),
        "vol_pct": 14.0,
        "t_expiry_years": 1.0 / 365.0,
        "estimated_charges_inr": Decimal("100"),
    }
    _, fly_pop = StrategyEngine._compute_portfolio_greeks_and_pop(
        [sp, sc, lp, lc], "EXPIRY_ZERO_DTE_DECAY", payoff_legs=_payoff([sp, sc, lp, lc]), **pop_kwargs
    )
    _, ib_pop = StrategyEngine._compute_portfolio_greeks_and_pop(
        [sp, sc, lp, lc], "IRON_BUTTERFLY", payoff_legs=_payoff([sp, sc, lp, lc]), **pop_kwargs
    )
    _, oi_pop = StrategyEngine._compute_portfolio_greeks_and_pop(
        [sp, lp], "OI_WALL_CREDIT_SPREAD", payoff_legs=_payoff([sp, lp]), **pop_kwargs
    )
    # Breakeven-based POP: ATM fly breakevens are 24500 +/- net credit (207),
    # so POP is the probability spot expires inside that band.
    assert fly_pop is not None and Decimal("55.00") <= fly_pop <= Decimal("85.00")
    assert ib_pop == fly_pop
    # Bull put spread breakeven is 24500 - 105 credit = 24395; POP = P(spot > BE).
    assert oi_pop is not None and Decimal("60.00") <= oi_pop <= Decimal("85.00")
    # Without payoff inputs POP is honestly unavailable, never fabricated.
    _, no_input_pop = StrategyEngine._compute_portfolio_greeks_and_pop([sp, lp], "OI_WALL_CREDIT_SPREAD")
    assert no_input_pop is None
