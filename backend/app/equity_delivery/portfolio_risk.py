"""Portfolio-level risk guardrails for Equity Delivery (Layer 4).

- Portfolio heat: sum of open stop-risk <= 4% of capital.
- Sector cap: risk-weighted sector exposure <= 25% of capital; at most 2
  positions per sector (same-sector names count as one bet).
- Max 6 concurrent positions.
- Drawdown ladder: -5% -> half size; -8% -> pause new entries.
- Cash reserve: deployed value <= 80% of capital (20% reserve).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

HEAT_CAP_PCT = 4.0
SECTOR_RISK_CAP_PCT = 25.0
MAX_POSITIONS = 6
MAX_PER_SECTOR = 2
CASH_RESERVE_MIN_PCT = 20.0
DD_HALF_SIZE_PCT = 5.0
DD_PAUSE_PCT = 8.0

LADDER_NORMAL = "NORMAL"
LADDER_HALF_SIZE = "HALF_SIZE"
LADDER_PAUSED = "PAUSED"


@dataclass(frozen=True)
class OpenRiskPosition:
    symbol: str
    sector: str
    qty: int
    entry_price: float
    current_price: float
    stop_loss: float

    @property
    def open_risk_inr(self) -> float:
        """Loss if the stop is hit from the current price (0 when locked)."""
        return max(0.0, (self.current_price - self.stop_loss)) * self.qty

    @property
    def value_inr(self) -> float:
        return self.current_price * self.qty


@dataclass(frozen=True)
class PortfolioRiskDecision:
    allowed: bool
    size_multiplier: float
    heat_pct: float
    heat_cap_pct: float
    deployed_pct: float
    cash_reserve_pct: float
    open_positions: int
    max_positions: int
    drawdown_pct: float
    ladder_state: str
    sector_risk: tuple[dict[str, Any], ...]
    correlation_warnings: tuple[str, ...]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "size_multiplier": self.size_multiplier,
            "heat_pct": self.heat_pct,
            "heat_cap_pct": self.heat_cap_pct,
            "deployed_pct": self.deployed_pct,
            "cash_reserve_pct": self.cash_reserve_pct,
            "open_positions": self.open_positions,
            "max_positions": self.max_positions,
            "drawdown_pct": self.drawdown_pct,
            "ladder_state": self.ladder_state,
            "sector_risk": list(self.sector_risk),
            "correlation_warnings": list(self.correlation_warnings),
            "reasons": list(self.reasons),
        }


def compute_drawdown_pct(equity_points: list[float]) -> float:
    """Max peak-to-trough drawdown % over an equity series (oldest first)."""
    peak = 0.0
    max_dd = 0.0
    for point in equity_points:
        peak = max(peak, point)
        if peak > 0:
            max_dd = max(max_dd, ((peak - point) / peak) * 100.0)
    return round(max_dd, 2)


def current_drawdown_pct(equity_points: list[float]) -> float:
    """Drawdown from the running peak to the latest point."""
    if not equity_points:
        return 0.0
    peak = max(equity_points)
    if peak <= 0:
        return 0.0
    return round(((peak - equity_points[-1]) / peak) * 100.0, 2)


def ladder_state_for_drawdown(drawdown_pct: float) -> tuple[str, float]:
    if drawdown_pct >= DD_PAUSE_PCT:
        return LADDER_PAUSED, 0.0
    if drawdown_pct >= DD_HALF_SIZE_PCT:
        return LADDER_HALF_SIZE, 0.5
    return LADDER_NORMAL, 1.0


def evaluate_portfolio_risk(
    *,
    capital_inr: float,
    open_positions: list[OpenRiskPosition],
    equity_points: list[float],
    proposed_sector: str | None = None,
    proposed_risk_inr: float = 0.0,
    proposed_value_inr: float = 0.0,
    heat_cap_pct: float = HEAT_CAP_PCT,
    sector_risk_cap_pct: float = SECTOR_RISK_CAP_PCT,
    max_positions: int = MAX_POSITIONS,
    cash_reserve_min_pct: float = CASH_RESERVE_MIN_PCT,
) -> PortfolioRiskDecision:
    cap = max(1.0, float(capital_inr))
    heat_inr = sum(p.open_risk_inr for p in open_positions) + max(0.0, proposed_risk_inr)
    heat_pct = round((heat_inr / cap) * 100.0, 2)
    deployed_inr = sum(p.value_inr for p in open_positions) + max(0.0, proposed_value_inr)
    deployed_pct = round((deployed_inr / cap) * 100.0, 2)
    cash_reserve_pct = round(100.0 - deployed_pct, 2)

    sector_risk_map: dict[str, float] = {}
    sector_counts: dict[str, int] = {}
    for p in open_positions:
        sec = (p.sector or "General").strip()
        sector_risk_map[sec] = sector_risk_map.get(sec, 0.0) + p.open_risk_inr
        sector_counts[sec] = sector_counts.get(sec, 0) + 1
    if proposed_sector and proposed_risk_inr > 0:
        sec = proposed_sector.strip()
        sector_risk_map[sec] = sector_risk_map.get(sec, 0.0) + proposed_risk_inr
        sector_counts[sec] = sector_counts.get(sec, 0) + 1

    sector_risk: tuple[dict[str, Any], ...] = tuple(
        {
            "sector": sec,
            "risk_pct": round((risk / cap) * 100.0, 2),
            "cap_pct": sector_risk_cap_pct,
            "positions": sector_counts.get(sec, 0),
        }
        for sec, risk in sorted(sector_risk_map.items(), key=lambda kv: kv[1], reverse=True)
    )

    warnings: list[str] = []
    for sec, count in sector_counts.items():
        if count >= 2:
            warnings.append(
                f"Correlated bet: {count} open positions in {sec} count as one sector bet"
            )

    dd = current_drawdown_pct(equity_points)
    ladder_state, dd_mult = ladder_state_for_drawdown(dd)

    reasons: list[str] = []
    if ladder_state == LADDER_PAUSED:
        reasons.append(f"DRAWDOWN_PAUSE: portfolio drawdown {dd:.1f}% >= {DD_PAUSE_PCT:.0f}% — new entries paused")
    elif ladder_state == LADDER_HALF_SIZE:
        reasons.append(f"DRAWDOWN_HALF_SIZE: drawdown {dd:.1f}% >= {DD_HALF_SIZE_PCT:.0f}% — half size")
    if heat_pct > heat_cap_pct:
        reasons.append(f"HEAT_CAP: projected heat {heat_pct:.2f}% exceeds {heat_cap_pct:.1f}% cap")
    for row in sector_risk:
        if row["risk_pct"] > sector_risk_cap_pct:
            reasons.append(
                f"SECTOR_RISK_CAP: {row['sector']} risk {row['risk_pct']:.2f}% exceeds {sector_risk_cap_pct:.0f}%"
            )
        if row["positions"] > MAX_PER_SECTOR:
            reasons.append(
                f"SECTOR_COUNT_CAP: {row['sector']} would hold {row['positions']} positions (max {MAX_PER_SECTOR})"
            )
    total_positions = len(open_positions) + (1 if proposed_value_inr > 0 else 0)
    if total_positions > max_positions:
        reasons.append(f"POSITION_CAP: {total_positions} positions exceeds max {max_positions}")
    if cash_reserve_pct < cash_reserve_min_pct:
        reasons.append(
            f"CASH_RESERVE: reserve {cash_reserve_pct:.1f}% below {cash_reserve_min_pct:.0f}% minimum"
        )

    blocking = [
        r for r in reasons if not r.startswith("DRAWDOWN_HALF_SIZE")
    ]
    allowed = not blocking
    return PortfolioRiskDecision(
        allowed=allowed,
        size_multiplier=dd_mult if allowed else 0.0,
        heat_pct=heat_pct,
        heat_cap_pct=heat_cap_pct,
        deployed_pct=deployed_pct,
        cash_reserve_pct=cash_reserve_pct,
        open_positions=len(open_positions),
        max_positions=max_positions,
        drawdown_pct=dd,
        ladder_state=ladder_state,
        sector_risk=sector_risk,
        correlation_warnings=tuple(warnings),
        reasons=tuple(reasons),
    )
