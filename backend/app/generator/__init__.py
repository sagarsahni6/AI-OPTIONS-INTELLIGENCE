"""Advanced POP Strategy Generator — engine package (Track A maths).

Service/API layers (Track B) import the engine interfaces from the
submodules: ``structures`` (chain view + enumeration), ``pop_engine``
(density/POP/EV), ``solver`` (pricing/gates/sizing/ranking),
``scenarios`` (Greeks/scenarios/adjustments) and ``calibration``.
"""

from app.generator.calibration import (
    POP_BUCKETS,
    apply_calibration,
    brier_score,
    bucket_label,
    fit_isotonic,
    fit_platt,
    summarize_buckets,
)
from app.generator.pop_engine import (
    DensityGrid,
    PopResult,
    build_density,
    build_physical_density,
    evaluate_pop_ev,
    integrate_pop_ev,
)
from app.generator.scenarios import adjustment_plan, greeks_now_and_target, scenario_table
from app.generator.solver import (
    CandidateEval,
    GeneratorConstraints,
    evaluate_candidate,
    price_template,
    rank_and_pareto,
)
from app.generator.structures import (
    ChainLeg,
    ChainView,
    StructureTemplate,
    build_chain_view,
    enumerate_structures,
    liquid_leg_keys,
)

__all__ = [
    "POP_BUCKETS",
    "CandidateEval",
    "ChainLeg",
    "ChainView",
    "DensityGrid",
    "GeneratorConstraints",
    "PopResult",
    "StructureTemplate",
    "adjustment_plan",
    "apply_calibration",
    "brier_score",
    "bucket_label",
    "build_chain_view",
    "build_density",
    "build_physical_density",
    "enumerate_structures",
    "evaluate_candidate",
    "evaluate_pop_ev",
    "fit_isotonic",
    "fit_platt",
    "greeks_now_and_target",
    "integrate_pop_ev",
    "liquid_leg_keys",
    "price_template",
    "rank_and_pareto",
    "scenario_table",
    "summarize_buckets",
]
