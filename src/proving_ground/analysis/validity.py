"""Which designs the gate may decide on. Constants come from the simulation evidence in
docs/STATS.md (python -m proving_ground.analysis.validation); outside them the gate is
inconclusive rather than relying on an interval whose coverage was not validated."""

from collections.abc import Mapping
from typing import Any

VALIDATION_VERSION = "design-validity/2"
# All coverage simulations (docs/STATS.md) were run at 90% two-sided only; other levels are not
# validated, so gate decisions at them are inconclusive. Descriptive comparisons still work.
VALIDATED_CONFIDENCE_LEVELS = (0.9,)
MIN_TASKS_SINGLE_SEED = 10  # continuity-corrected Newcombe interval validated from this many
MIN_TASKS_REPEATED_SEED = 40  # task-cluster t interval: all tested scenarios >= 0.889 from here
MIN_RESOLVED_PER_ARM_COST = 20  # cost-per-resolved bootstrap: tested coverage >= 0.883 from here


def _confidence_reasons(confidence: Any) -> list[str]:
    if confidence in VALIDATED_CONFIDENCE_LEVELS:
        return []
    return [f"unvalidated_confidence: {confidence!r} not in {list(VALIDATED_CONFIDENCE_LEVELS)}"]


def design_support(design: Mapping[str, Any], estimate: Mapping[str, Any]) -> dict[str, Any]:
    """Is the primary quality interval inside the validated domain?"""
    reasons = _confidence_reasons(estimate.get("confidence"))
    single = design["single_seed_per_task"]
    floor = MIN_TASKS_SINGLE_SEED if single else MIN_TASKS_REPEATED_SEED
    if design["n_tasks"] < floor:
        reasons.append(f"unvalidated_small_sample: {design['n_tasks']} tasks < {floor}")
    if estimate["ci"] is None:
        reasons.append("no_interval: fewer than 2 tasks")
    if estimate.get("interval_degenerate"):
        reasons.append("degenerate_zero_variance: all per-task differences identical")
    return {
        "version": VALIDATION_VERSION,
        "design": "single_seed" if single else "repeated_seed",
        "supported": not reasons, "reasons": reasons,
        "validated_confidence_levels": list(VALIDATED_CONFIDENCE_LEVELS),
    }  # fmt: skip


def cost_support(
    cost: Mapping[str, Any], n_tasks: int, resolved: tuple[int, int], confidence: float
) -> dict[str, Any]:
    """Is the cost-per-resolved ratio bootstrap inside its validated domain?"""
    reasons = _confidence_reasons(confidence)
    if not cost["complete"]:
        reasons.append("cost_data_incomplete")
    if n_tasks < MIN_TASKS_REPEATED_SEED:
        reasons.append(f"unvalidated_small_sample: {n_tasks} tasks < {MIN_TASKS_REPEATED_SEED}")
    low = [a for a, k in zip(("base", "candidate"), resolved, strict=True)
           if k < MIN_RESOLVED_PER_ARM_COST]  # fmt: skip
    if low:
        reasons.append(f"too_few_successes: {'/'.join(low)} < {MIN_RESOLVED_PER_ARM_COST} resolved"
                       " (ratio bootstrap is conditioned on resamples with successes)")  # fmt: skip
    return {
        "version": VALIDATION_VERSION,
        "supported": not reasons,
        "reasons": reasons,
        "validated_confidence_levels": list(VALIDATED_CONFIDENCE_LEVELS),
    }
