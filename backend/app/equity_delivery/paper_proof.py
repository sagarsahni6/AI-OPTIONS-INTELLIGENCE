"""Paper-proof tracking for Equity Delivery (Layer 6).

Live CNC unlock criteria (ALL required, then Sagar's explicit approval via
the existing LIVE_APPROVAL_REQUIRED gate — this module never unlocks
anything by itself):
- >= 50 closed paper trades
- >= 8 weeks span (first entry to last exit)
- positive post-cost expectancy (R)
- max drawdown < 8%
- factor precision stable across the first/second halves of the sample
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from app.equity_delivery.portfolio_risk import compute_drawdown_pct

MIN_PAPER_TRADES = 50
MIN_WEEKS_SPAN = 8.0
MAX_DRAWDOWN_PCT = 8.0
PRECISION_STABILITY_PP = 15.0


@dataclass(frozen=True)
class JournalTrade:
    symbol: str
    entry_date: date
    exit_date: date | None
    r_multiple: float | None
    pnl_inr: float
    setup_type: str = ""
    factor_scores: dict[str, float] | None = None


@dataclass(frozen=True)
class ProofCriterion:
    key: str
    label: str
    met: bool
    current: str
    required: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "met": self.met,
            "current": self.current,
            "required": self.required,
        }


def _precision_stable(trades: list[JournalTrade]) -> tuple[bool, str]:
    """Win-rate stability between sample halves (proxy for factor precision
    stability until per-factor ledgers are deep)."""
    closed = [t for t in trades if t.r_multiple is not None]
    if len(closed) < 20:
        return False, f"needs >= 20 closed trades (have {len(closed)})"
    mid = len(closed) // 2
    first, second = closed[:mid], closed[mid:]
    wr1 = sum(1 for t in first if (t.r_multiple or 0) > 0) / len(first) * 100.0
    wr2 = sum(1 for t in second if (t.r_multiple or 0) > 0) / len(second) * 100.0
    delta = abs(wr2 - wr1)
    return delta <= PRECISION_STABILITY_PP, f"half-sample win-rate delta {delta:.1f}pp"


def evaluate_paper_proof(
    trades: list[JournalTrade],
    *,
    capital_inr: float,
) -> dict[str, Any]:
    closed = [t for t in trades if t.exit_date is not None and t.r_multiple is not None]
    closed_sorted = sorted(closed, key=lambda t: (t.exit_date or t.entry_date))

    n = len(closed_sorted)
    expectancy = round(sum(float(t.r_multiple or 0.0) for t in closed_sorted) / n, 3) if n else 0.0

    weeks_span = 0.0
    if closed_sorted:
        first_entry = min(t.entry_date for t in closed_sorted)
        last_exit = max(t.exit_date for t in closed_sorted if t.exit_date)
        weeks_span = round((last_exit - first_entry).days / 7.0, 1)

    equity = [capital_inr]
    running = capital_inr
    for t in closed_sorted:
        running += t.pnl_inr
        equity.append(running)
    max_dd = compute_drawdown_pct(equity)

    stable, stable_note = _precision_stable(closed_sorted)

    criteria = [
        ProofCriterion(
            "paper_trades",
            "Closed paper trades",
            n >= MIN_PAPER_TRADES,
            str(n),
            f">= {MIN_PAPER_TRADES}",
        ),
        ProofCriterion(
            "weeks_span",
            "Evidence span",
            weeks_span >= MIN_WEEKS_SPAN,
            f"{weeks_span:.1f} weeks",
            f">= {MIN_WEEKS_SPAN:.0f} weeks",
        ),
        ProofCriterion(
            "expectancy",
            "Post-cost expectancy (R)",
            expectancy > 0,
            f"{expectancy:+.3f}R",
            "> 0R",
        ),
        ProofCriterion(
            "drawdown",
            "Max drawdown",
            max_dd < MAX_DRAWDOWN_PCT,
            f"{max_dd:.1f}%",
            f"< {MAX_DRAWDOWN_PCT:.0f}%",
        ),
        ProofCriterion(
            "precision_stability",
            "Factor precision stability",
            stable,
            stable_note,
            f"delta <= {PRECISION_STABILITY_PP:.0f}pp",
        ),
    ]
    all_met = all(c.met for c in criteria)
    return {
        "criteria": [c.to_dict() for c in criteria],
        "all_met": all_met,
        "paper_trades": n,
        "weeks_span": weeks_span,
        "expectancy_r": expectancy,
        "max_drawdown_pct": max_dd,
    }


def journal_summary(trades: list[JournalTrade]) -> dict[str, Any]:
    closed = [t for t in trades if t.r_multiple is not None]
    if not closed:
        return {
            "total_trades": 0,
            "expectancy_r": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "avg_r_win": 0.0,
            "avg_r_loss": 0.0,
            "max_drawdown_pct": 0.0,
            "by_setup": [],
        }
    wins = [t for t in closed if (t.r_multiple or 0) > 0]
    losses = [t for t in closed if (t.r_multiple or 0) <= 0]
    gross_win = sum(t.pnl_inr for t in wins)
    gross_loss = abs(sum(t.pnl_inr for t in losses))
    by_setup_map: dict[str, list[float]] = {}
    for t in closed:
        by_setup_map.setdefault(t.setup_type or "UNKNOWN", []).append(float(t.r_multiple or 0.0))
    equity = [100.0]
    running = 100.0
    for t in sorted(closed, key=lambda x: (x.exit_date or x.entry_date)):
        running += float(t.r_multiple or 0.0)
        equity.append(running)
    return {
        "total_trades": len(closed),
        "expectancy_r": round(sum(float(t.r_multiple or 0.0) for t in closed) / len(closed), 3),
        "win_rate_pct": round((len(wins) / len(closed)) * 100.0, 1),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else round(max(1.0, gross_win), 2),
        "avg_r_win": round(sum(float(t.r_multiple or 0.0) for t in wins) / len(wins), 3) if wins else 0.0,
        "avg_r_loss": round(sum(float(t.r_multiple or 0.0) for t in losses) / len(losses), 3) if losses else 0.0,
        "max_drawdown_pct": compute_drawdown_pct(equity),
        "by_setup": [
            {
                "setup_type": key,
                "trades": len(vals),
                "expectancy_r": round(sum(vals) / len(vals), 3),
            }
            for key, vals in sorted(by_setup_map.items())
        ],
    }
