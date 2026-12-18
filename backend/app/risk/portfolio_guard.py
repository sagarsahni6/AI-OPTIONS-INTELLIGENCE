from __future__ import annotations

import contextlib
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.sector import compute_sector_rotation_and_correlation
from app.brokers.base import BrokerAdapter
from app.core.logging import get_logger

logger = get_logger(__name__)

_DEFAULT_INDEX_CLUSTER = {"NIFTY", "BANKNIFTY", "FINNIFTY"}


def _fallback_pair_corr(sym_a: str, sym_b: str) -> float:
    a = sym_a.strip().upper()
    b = sym_b.strip().upper()
    if a == b:
        return 1.0
    if a in _DEFAULT_INDEX_CLUSTER and b in _DEFAULT_INDEX_CLUSTER:
        return 0.84
    if {a, b}.issubset({"TCS", "INFY"}):
        return 0.80
    if {a, b}.issubset({"HDFCBANK", "ICICIBANK", "AXISBANK", "SBIN"}):
        return 0.78
    return 0.35


async def get_correlation_matrix_safe(
    db: AsyncSession,
    broker: BrokerAdapter,
) -> dict[str, dict[str, float]]:
    try:
        sec = await compute_sector_rotation_and_correlation(db, broker)
        mat = sec.get("correlation_matrix")
        return dict(mat) if isinstance(mat, dict) else {}
    except Exception as exc:
        logger.debug("correlation_matrix_fallback", error=str(exc))
        with contextlib.suppress(Exception):
            await db.rollback()
        return {}


def lookup_correlation(
    matrix: dict[str, dict[str, float]],
    sym_a: str,
    sym_b: str,
) -> float:
    a = sym_a.strip().upper()
    b = sym_b.strip().upper()
    if a in matrix and b in matrix[a]:
        return float(matrix[a][b])
    if b in matrix and a in matrix[b]:
        return float(matrix[b][a])
    return _fallback_pair_corr(a, b)


def infer_position_direction(side: str, option_type_hint: str | None = None, trading_symbol: str = "") -> str:
    s = side.upper()
    opt = (option_type_hint or "").upper()
    if not opt:
        if trading_symbol.endswith("CE"):
            opt = "CE"
        elif trading_symbol.endswith("PE"):
            opt = "PE"
    if opt == "CE":
        return "BULLISH" if s == "BUY" else "BEARISH"
    if opt == "PE":
        return "BEARISH" if s == "BUY" else "BULLISH"
    return "BULLISH" if s == "BUY" else "BEARISH"


def evaluate_portfolio_entry_guard(
    *,
    open_positions: list[Any],
    candidate_underlying: str,
    candidate_direction: str,
    correlation_matrix: dict[str, dict[str, float]],
    max_correlated_positions: int = 1,
    corr_threshold: float = 0.78,
    max_abs_portfolio_delta: float = 500.0,
    current_portfolio_delta: Decimal | float = 0.0,
    candidate_net_delta: float = 0.0,
) -> dict[str, Any]:
    """Enforce correlation cluster & portfolio net-Delta concentration guardrails before new entry."""
    cand_sym = candidate_underlying.strip().upper()
    cand_dir = candidate_direction.strip().upper()

    # Neutral spreads diversify directional exposure cleanly
    if cand_dir == "NEUTRAL":
        return {
            "allowed": True,
            "reason": "NEUTRAL_DIVERSIFYING",
            "correlated_matches": [],
            "projected_portfolio_delta": round(float(current_portfolio_delta) + candidate_net_delta, 2),
        }

    open_dir_by_underlying: dict[str, str] = {}
    baskets: dict[str, list[Any]] = {}
    for pos in open_positions:
        u = str(getattr(pos, "underlying_name", None) or getattr(pos, "trading_symbol", "")[:5]).upper()
        b_id = str(getattr(pos, "basket_id", None) or getattr(pos, "id", id(pos)))
        baskets.setdefault(f"{u}::{b_id}", []).append(pos)

    for key, legs in baskets.items():
        u = key.split("::", 1)[0]
        if len(legs) >= 4:
            continue  # neutral condors/flies don't count as directional cluster exposure
        if len(legs) == 1:
            p = legs[0]
            p_dir = infer_position_direction(str(p.side), trading_symbol=str(p.trading_symbol))
            open_dir_by_underlying[u] = p_dir
        else:
            dirs = {infer_position_direction(str(p.side), trading_symbol=str(p.trading_symbol)) for p in legs}
            if len(dirs) == 1:
                open_dir_by_underlying[u] = next(iter(dirs))

    correlated_matches: list[dict[str, Any]] = []
    for open_u, open_dir in open_dir_by_underlying.items():
        if open_dir != cand_dir:
            continue
        corr = lookup_correlation(correlation_matrix, cand_sym, open_u)
        if corr >= corr_threshold:
            correlated_matches.append({"underlying": open_u, "direction": open_dir, "correlation": corr})

    if len(correlated_matches) >= max(1, max_correlated_positions):
        peers = ", ".join(f"{m['underlying']} (r={m['correlation']:.2f})" for m in correlated_matches)
        return {
            "allowed": False,
            "code": "SKIPPED_CORRELATION_CAP",
            "reason": f"Correlated {cand_dir} exposure already open on {peers}",
            "correlated_matches": correlated_matches,
            "projected_portfolio_delta": round(float(current_portfolio_delta) + candidate_net_delta, 2),
        }

    proj_delta = round(float(current_portfolio_delta) + candidate_net_delta, 2)
    same_sign = (
        (float(current_portfolio_delta) > 0 and candidate_net_delta > 0)
        or (float(current_portfolio_delta) < 0 and candidate_net_delta < 0)
    )
    if same_sign and abs(proj_delta) > max_abs_portfolio_delta:
        return {
            "allowed": False,
            "code": "SKIPPED_PORTFOLIO_DELTA_CAP",
            "reason": f"Projected portfolio Net Delta {proj_delta:+.1f} exceeds cap ±{max_abs_portfolio_delta:.0f}",
            "correlated_matches": correlated_matches,
            "projected_portfolio_delta": proj_delta,
        }

    return {
        "allowed": True,
        "code": "OK",
        "reason": "Portfolio correlation & Greeks balanced",
        "correlated_matches": correlated_matches,
        "projected_portfolio_delta": proj_delta,
    }
