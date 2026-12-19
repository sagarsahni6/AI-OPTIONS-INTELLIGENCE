"""Counterfactual shadow ledger (Workstream S2).

Persists every generated candidate with a features snapshot, settles each
with simulated managed exits at bid/ask under the full cost model, and
exposes expectancy / veto-precision / calibration analytics. Read-only with
respect to trading: failures are logged, never raised into trade paths.
"""

from app.shadow.calibration import calibrated_probability
from app.shadow.service import (
    calibration_dataset,
    compute_veto_precision,
    expectancy_by_strategy_regime,
    mark_executed,
    record_generated_candidates,
    settle_due_candidates,
    shadow_summary,
    veto_precision,
)

__all__ = [
    "calibrated_probability",
    "calibration_dataset",
    "compute_veto_precision",
    "expectancy_by_strategy_regime",
    "mark_executed",
    "record_generated_candidates",
    "settle_due_candidates",
    "shadow_summary",
    "veto_precision",
]
