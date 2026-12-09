from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.ai.agents.definitions import AGENT_BY_KEY
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.ai.schemas.analysis import AgentOutputEnvelope, AIBias
from app.backtesting.data_loader import generate_synthetic_historical_dataset
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.strategies.base import StrategyLegBlueprint
from app.strategies.engine import StrategyEngine
from app.strategies.registry import STRATEGY_BY_CODE, STRATEGY_CATALOG
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate


def _make_leg(
    *,
    symbol: str = "NIFTY03DEC2625000CE",
    option_type: str = "CE",
    side: str = "BUY",
    strike: Decimal = Decimal("25000"),
    entry_price: Decimal = Decimal("145.00"),
) -> StrategyLegBlueprint:
    return StrategyLegBlueprint(
        token=f"tok_{symbol}",
        trading_symbol=symbol,
        option_type=option_type,
        side=side,
        strike_price=strike,
        expiry_date=date(2026, 12, 3),
        lot_size=75,
        lots=1,
        entry_price=entry_price,
        bid_price=entry_price - Decimal("0.25"),
        ask_price=entry_price + Decimal("0.25"),
        liquidity_score=Decimal("86.00"),
    )


def test_quant_edge_scoring_vetoes_and_vrp_cold_start() -> None:
    # 1. Negative VRP must hard-veto credit selling strategies
    credit_spec = STRATEGY_BY_CODE["OI_WALL_CREDIT_SPREAD"]
    credit_legs = [
        _make_leg(symbol="NIFTY03DEC2624800PE", option_type="PE", side="SELL", strike=Decimal("24800")),
        _make_leg(symbol="NIFTY03DEC2624600PE", option_type="PE", side="BUY", strike=Decimal("24600")),
    ]
    neg_vrp_ctx = QuantEdgeContext(
        spot_price=Decimal("25000"),
        total_net_gex=Decimal("50000"),
        gamma_flip_strike=Decimal("24900"),
        max_pain_strike=Decimal("25000"),
        oi_resistance_strike=Decimal("25300"),
        oi_support_strike=Decimal("24800"),
        pcr_oi=Decimal("1.18"),
        parkinson_hv_pct=Decimal("14.50"),
        iv_history_status="INSUFFICIENT_HISTORY",
        supertrend_direction="BULLISH",
        adx_14=Decimal("24.0"),
        orb_status="INSIDE",
    )
    res_credit_wait = score_strategy_candidate(
        spec=credit_spec,
        market_regime="BULLISH_TREND",
        legs=credit_legs,
        reward_to_risk=Decimal("0.45"),
        atm_iv_pct=Decimal("11.00"),
        hv_20_pct=Decimal("14.50"),
        mtf_alignment_score=3,
        order_flow_ratio=0.15,
        direction="BULLISH",
        quant_context=neg_vrp_ctx,
    )
    assert res_credit_wait.status == "WAIT"
    assert "NEGATIVE_VRP_CHEAP_PREMIUM" in res_credit_wait.breakdown["veto_reasons"]

    # 2. Positive GEX pinning right below Call OI resistance must veto long call chase
    mom_spec = STRATEGY_BY_CODE["LONG_CALL_MOMENTUM"]
    wall_trap_ctx = QuantEdgeContext(
        spot_price=Decimal("25000"),
        total_net_gex=Decimal("120000"),
        gamma_flip_strike=Decimal("24850"),
        oi_resistance_strike=Decimal("25040"),
        oi_support_strike=Decimal("24700"),
        pcr_oi=Decimal("0.95"),
        dominant_positioning="CALL_WRITING_RESISTANCE",
        parkinson_hv_pct=Decimal("12.00"),
        supertrend_direction="BULLISH",
        adx_14=Decimal("26.0"),
    )
    res_wall_wait = score_strategy_candidate(
        spec=mom_spec,
        market_regime="BULLISH_TREND",
        legs=[_make_leg()],
        reward_to_risk=Decimal("2.00"),
        atm_iv_pct=Decimal("13.00"),
        hv_20_pct=Decimal("12.00"),
        mtf_alignment_score=55,
        order_flow_ratio=0.25,
        direction="BULLISH",
        quant_context=wall_trap_ctx,
    )
    assert res_wall_wait.status == "WAIT"
    assert "SPOT_PINNED_UNDER_CALL_WALL" in res_wall_wait.breakdown["veto_reasons"]

    # 3. Negative GEX gamma squeeze with clean headroom & bullish flow qualifies cleanly
    sq_spec = STRATEGY_BY_CODE["GAMMA_SQUEEZE_MOMENTUM"]
    neg_gex_ctx = QuantEdgeContext(
        spot_price=Decimal("25000"),
        total_net_gex=Decimal("-180000"),
        gamma_flip_strike=Decimal("24950"),
        oi_resistance_strike=Decimal("25500"),
        oi_support_strike=Decimal("24800"),
        pcr_oi=Decimal("1.25"),
        dominant_positioning="LONG_CALL_ACCUMULATION",
        parkinson_hv_pct=Decimal("14.00"),
        supertrend_direction="BULLISH",
        adx_14=Decimal("29.0"),
        cpr={"cpr_width_pct": "0.28"},
        orb_status="ORB_BULLISH_BREAKOUT",
    )
    res_sq = score_strategy_candidate(
        spec=sq_spec,
        market_regime="BULLISH_TREND",
        legs=[_make_leg()],
        reward_to_risk=Decimal("2.10"),
        atm_iv_pct=Decimal("13.50"),
        hv_20_pct=Decimal("14.00"),
        historical_expectancy_inr=Decimal("420.00"),
        historical_profit_factor=Decimal("1.75"),
        mtf_alignment_score=70,
        order_flow_ratio=0.35,
        direction="BULLISH",
        quant_context=neg_gex_ctx,
    )
    assert res_sq.status == "CANDIDATE"
    assert res_sq.breakdown["veto_reasons"] == []
    assert float(res_sq.breakdown["quant_edge_pts"]) >= 12.0

    # 4. Max-Pain Iron Fly in +GEX sideways range with positive VRP cold-start proxy qualifies
    fly_spec = STRATEGY_BY_CODE["MAX_PAIN_IRON_FLY"]
    pin_ctx = QuantEdgeContext(
        spot_price=Decimal("25010"),
        total_net_gex=Decimal("220000"),
        gamma_flip_strike=Decimal("24800"),
        max_pain_strike=Decimal("25000"),
        oi_resistance_strike=Decimal("25300"),
        oi_support_strike=Decimal("24700"),
        pcr_oi=Decimal("1.02"),
        parkinson_hv_pct=Decimal("13.50"),
        iv_history_status="INSUFFICIENT_HISTORY",
        adx_14=Decimal("16.5"),
    )
    res_fly = score_strategy_candidate(
        spec=fly_spec,
        market_regime="SIDEWAYS_RANGE",
        legs=[
            _make_leg(symbol="PE_S", option_type="PE", side="SELL", strike=Decimal("25000")),
            _make_leg(symbol="CE_S", option_type="CE", side="SELL", strike=Decimal("25000")),
            _make_leg(symbol="PE_B", option_type="PE", side="BUY", strike=Decimal("24900"), entry_price=Decimal("70")),
            _make_leg(symbol="CE_B", option_type="CE", side="BUY", strike=Decimal("25100"), entry_price=Decimal("70")),
        ],
        reward_to_risk=Decimal("0.55"),
        atm_iv_pct=Decimal("18.50"),
        hv_20_pct=Decimal("13.50"),
        historical_expectancy_inr=Decimal("280.00"),
        historical_profit_factor=Decimal("1.55"),
        mtf_alignment_score=0,
        order_flow_ratio=0.05,
        direction="NEUTRAL",
        quant_context=pin_ctx,
    )
    assert res_fly.status == "CANDIDATE"
    assert res_fly.breakdown["gex_regime"] == "POSITIVE_GEX"
    assert res_fly.breakdown["vrp_pct"] == "5.00"
    assert res_fly.breakdown["veto_reasons"] == []


async def test_budget_calibrated_wings_and_new_strategy_catalog(db_session) -> None:
    assert len(STRATEGY_CATALOG) >= 21
    for spec in STRATEGY_CATALOG:
        assert spec.is_defined_risk is True

    engine = StrategyEngine(broker=MockBrokerAdapter())
    result = await engine.generate_candidates(
        db_session,
        underlying="NIFTY",
        timeframe="5m",
        capital_inr=Decimal("300000.00"),
        risk_pct=Decimal("2.00"),
    )
    codes = {c["strategy_code"] for c in result["candidates"]}
    expected_trending_new = {
        "VWAP_CPR_PULLBACK",
        "GAMMA_SQUEEZE_MOMENTUM",
        "OI_WALL_CREDIT_SPREAD",
    }
    assert expected_trending_new.issubset(codes)
    for cand in result["candidates"]:
        assert "quant_edge_pts" in cand["score_breakdown"]
        assert "veto_reasons" in cand

    # Verify sideways-regime new strategies + budget-calibrated wing tightening
    chain = await engine.analytics.get_enriched_option_chain(db_session, "NIFTY")
    strikes = chain["strikes"]
    expiry_dt = date.fromisoformat(chain["expiry_date"])
    for sideways_code in ("MAX_PAIN_IRON_FLY", "LOW_IV_BB_SQUEEZE_STRADDLE"):
        s_dir, s_legs = engine._assemble_legs(
            STRATEGY_BY_CODE[sideways_code],
            strikes,
            expiry_dt,
            "SIDEWAYS_RANGE",
            "NEUTRAL",
            chain_meta=chain,
            risk_budget_inr=Decimal("2500.00"),
        )
        assert s_dir == "NEUTRAL"
        assert len(s_legs) >= 2

    center = engine._pick_strike_row(strikes, 0)
    assert center is not None
    tight_legs = engine._fit_iron_fly_to_budget(strikes, center, expiry_dt, Decimal("500.00"))
    wide_legs = engine._fit_iron_fly_to_budget(strikes, center, expiry_dt, Decimal("50000.00"))
    assert len(tight_legs) == 4 and len(wide_legs) == 4
    tight_width = abs(tight_legs[3].strike_price - tight_legs[2].strike_price)
    wide_width = abs(wide_legs[3].strike_price - wide_legs[2].strike_price)
    assert tight_width <= wide_width


def test_orchestrator_consensus_counts_market_regime_and_excludes_vetoed() -> None:
    strat_agent = AGENT_BY_KEY["strategy"]
    assert strat_agent.prompt_version == "v2.1.0"
    assert "50,000" not in strat_agent.system_prompt
    assert "account_context" in strat_agent.system_prompt

    def _env(key: str, bias: AIBias, conf: int) -> AgentOutputEnvelope:
        return AgentOutputEnvelope(
            agent_key=key,
            summary=f"{key} analysis summary.",
            bias=bias,
            confidence=conf,
            observations=["Obs"],
            warnings=[],
            invalidating_conditions=["Invalidate"],
        )

    # Minority signal only: market_regime (0.11 * 90 = +9.9) + risk (0.06 * 80 = +4.8) = +14.7 < 22.0 => NEUTRAL
    outputs = {
        "strategy": _env("strategy", AIBias.NEUTRAL, 50),
        "technical": _env("technical", AIBias.NEUTRAL, 50),
        "options_chain": _env("options_chain", AIBias.NEUTRAL, 50),
        "greeks_volatility": _env("greeks_volatility", AIBias.NEUTRAL, 50),
        "scalping": _env("scalping", AIBias.NEUTRAL, 50),
        "microstructure_trap": _env("microstructure_trap", AIBias.NEUTRAL, 50),
        "portfolio_exposure": _env("portfolio_exposure", AIBias.NEUTRAL, 50),
        "market_regime": _env("market_regime", AIBias.BULLISH, 90),
        "risk": _env("risk", AIBias.BULLISH, 80),
    }
    snap = {
        "regime": {"regime": "BULLISH_TREND", "bias": "NEUTRAL"},
        "scored_strategy_candidates": [
            {
                "strategy_code": "OI_WALL_CREDIT_SPREAD",
                "direction": "BULLISH",
                "trading_style": "INTRADAY",
                "status": "WAIT",
                "quality_score": "48.00",
                "capital_feasible": True,
                "veto_reasons": ["NEGATIVE_VRP_FOR_CREDIT_SELLING"],
            },
            {
                "strategy_code": "VWAP_CPR_PULLBACK",
                "direction": "BULLISH",
                "trading_style": "INTRADAY",
                "status": "CANDIDATE",
                "quality_score": "84.00",
                "quant_edge_pts": "16.5",
                "reward_to_risk": "2.10",
                "capital_feasible": True,
                "veto_reasons": [],
            },
        ],
    }
    weak_bias, weak_summary = MultiAgentOrchestrator._compute_agent_consensus(outputs, snap)
    assert weak_bias == AIBias.NEUTRAL
    assert weak_summary["weighted_score"] < 22.0

    # Full core consensus (>= 62.5% agreement + >= 22.0 weighted score) => BULLISH
    strong_outputs = {
        "strategy": _env("strategy", AIBias.BULLISH, 85),
        "technical": _env("technical", AIBias.BULLISH, 82),
        "options_chain": _env("options_chain", AIBias.BULLISH, 78),
        "greeks_volatility": _env("greeks_volatility", AIBias.BULLISH, 75),
        "scalping": _env("scalping", AIBias.BULLISH, 76),
        "microstructure_trap": _env("microstructure_trap", AIBias.BULLISH, 74),
        "portfolio_exposure": _env("portfolio_exposure", AIBias.NEUTRAL, 60),
        "market_regime": _env("market_regime", AIBias.BULLISH, 88),
        "risk": _env("risk", AIBias.NEUTRAL, 70),
    }
    bias, summary = MultiAgentOrchestrator._compute_agent_consensus(strong_outputs, snap)
    assert bias == AIBias.BULLISH
    assert summary["weighted_score"] >= 22.0
    assert summary["agreement_pct"] >= 62.5

    # Must skip vetoed candidate and select non-vetoed VWAP_CPR_PULLBACK
    picked = MultiAgentOrchestrator._build_strategy_candidates(snap, AIBias.BULLISH)
    assert [c.strategy_code for c in picked] == ["VWAP_CPR_PULLBACK"]

    # When all candidates are vetoed, fallback must not leak unvetoed stubs
    snap_all_vetoed = {
        "regime": {"regime": "BULLISH_TREND", "bias": "BULLISH"},
        "scored_strategy_candidates": [snap["scored_strategy_candidates"][0]],
    }
    assert MultiAgentOrchestrator._build_strategy_candidates(snap_all_vetoed, AIBias.BULLISH) == []


def test_backtester_new_strategies_and_quant_filter_parity() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 13),
    )
    bt = EventDrivenBacktester()
    for code in (
        "VWAP_CPR_PULLBACK",
        "GAMMA_SQUEEZE_MOMENTUM",
        "OI_WALL_CREDIT_SPREAD",
        "MAX_PAIN_IRON_FLY",
        "LOW_IV_BB_SQUEEZE_STRADDLE",
        "BROKEN_WING_BUTTERFLY",
        "SKEWED_IV_CREDIT_SPREAD",
        "MEAN_REVERSION_VWAP_CONDOR",
    ):
        trades, metrics, _ = bt.simulate(
            ds,
            BacktestConfig(
                strategy_code=code,
                underlying_name="NIFTY",
                start_date=date(2026, 11, 2),
                end_date=date(2026, 11, 13),
                enable_quant_filters=True,
            ),
        )
        assert isinstance(trades, list)
        assert "profit_factor" in metrics

    trades_filtered, m_filtered, _ = bt.simulate(
        ds,
        BacktestConfig(
            strategy_code="LONG_CALL_MOMENTUM",
            underlying_name="NIFTY",
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 13),
            enable_quant_filters=True,
        ),
    )
    trades_raw, m_raw, _ = bt.simulate(
        ds,
        BacktestConfig(
            strategy_code="LONG_CALL_MOMENTUM",
            underlying_name="NIFTY",
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 13),
            enable_quant_filters=False,
        ),
    )
    assert len(trades_filtered) <= len(trades_raw)
    assert m_filtered is not None and m_raw is not None
