"""Relative-strength ranking for Equity Delivery candidates.

Delivery profits concentrate in leaders. Candidates are ranked by blended
3m/6m relative strength vs Nifty (and vs their sector index when sector
candles are available); only the top quintile (percentile >= 80) can reach
"actionable" status.
"""

from __future__ import annotations

from dataclasses import dataclass

SESSIONS_3M = 63
SESSIONS_6M = 126
TOP_QUINTILE_PCT = 80.0
MIN_RS_UNIVERSE_SIZE = 3


@dataclass(frozen=True)
class RSMetrics:
    symbol: str
    ret_3m_pct: float | None
    ret_6m_pct: float | None
    rs_vs_nifty: float | None  # blended excess return (pp)
    rs_vs_sector: float | None
    rs_blended: float | None
    data_status: str  # FULL | PARTIAL | UNAVAILABLE


def _period_return_pct(closes: list[float], sessions: int) -> float | None:
    if len(closes) <= sessions:
        return None
    start = closes[-sessions - 1]
    end = closes[-1]
    if start <= 0:
        return None
    return round(((end - start) / start) * 100.0, 2)


def _excess(stock: list[float], bench: list[float]) -> float | None:
    parts: list[tuple[float, float]] = []
    r3_s, r3_b = _period_return_pct(stock, SESSIONS_3M), _period_return_pct(bench, SESSIONS_3M)
    r6_s, r6_b = _period_return_pct(stock, SESSIONS_6M), _period_return_pct(bench, SESSIONS_6M)
    if r3_s is not None and r3_b is not None:
        parts.append((r3_s - r3_b, 0.6))
    if r6_s is not None and r6_b is not None:
        parts.append((r6_s - r6_b, 0.4))
    if not parts:
        return None
    total_w = sum(w for _, w in parts)
    return round(sum(v * w for v, w in parts) / total_w, 2)


def compute_rs_metrics(
    symbol: str,
    stock_closes: list[float],
    nifty_closes: list[float],
    sector_closes: list[float] | None = None,
) -> RSMetrics:
    stock = [float(c) for c in stock_closes if c and float(c) > 0]
    nifty = [float(c) for c in nifty_closes if c and float(c) > 0]
    ret3 = _period_return_pct(stock, SESSIONS_3M)
    ret6 = _period_return_pct(stock, SESSIONS_6M)
    rs_nifty = _excess(stock, nifty)
    rs_sector = _excess(stock, [float(c) for c in sector_closes if c and float(c) > 0]) if sector_closes else None

    if rs_nifty is None:
        return RSMetrics(symbol, ret3, ret6, None, rs_sector, None, "UNAVAILABLE")
    if rs_sector is not None:
        blended = round(0.6 * rs_nifty + 0.4 * rs_sector, 2)
        status = "FULL"
    else:
        blended = rs_nifty
        status = "PARTIAL"
    return RSMetrics(symbol, ret3, ret6, rs_nifty, rs_sector, blended, status)


def rank_percentiles(metrics: list[RSMetrics], *, min_peers: int = 1) -> dict[str, float]:
    """Percentile rank (0-100) of rs_blended across the scanned universe.

    Symbols without RS data are omitted (caller treats them as unranked,
    which fails the top-quintile gate honestly). When fewer than ``min_peers``
    symbols have valid RS data, returns ``{}`` so a lone survivor during a
    degraded/rate-limited scan cannot self-rank at 100.0%.
    """
    ranked = sorted(
        (m for m in metrics if m.rs_blended is not None),
        key=lambda m: float(m.rs_blended or 0.0),
    )
    if not ranked or len(ranked) < max(1, min_peers):
        return {}
    out: dict[str, float] = {}
    n = len(ranked)
    for idx, m in enumerate(ranked):
        # Percentile of this symbol: share of universe at or below it.
        out[m.symbol] = round(((idx + 1) / n) * 100.0, 1)
    return out


def passes_rs_gate(rs_rank_pct: float | None) -> bool:
    return rs_rank_pct is not None and rs_rank_pct >= TOP_QUINTILE_PCT
