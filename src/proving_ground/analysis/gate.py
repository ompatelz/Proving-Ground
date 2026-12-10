"""Versioned pass/fail/inconclusive gate policy over a paired comparison."""

import math
import random
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any

from proving_ground.analysis.compare import ANALYSIS_VERSION, COMPARISON_SCHEMA, compare
from proving_ground.analysis.power import cell_probs, draw_table
from proving_ground.analysis.stats import newcombe_paired, wilson
from proving_ground.analysis.validity import MIN_TASKS_SINGLE_SEED
from proving_ground.contracts import fingerprint

POLICY_SCHEMA = "pg-gate-policy/1"
MDE_KEYS = frozenset({"discordance", "task_concentration", "effect_sd"})
GATE_SCHEMA = "pg-gate/1"
PASS, FAIL, INCONCLUSIVE = "pass", "fail", "inconclusive"


@dataclass(frozen=True)
class GatePolicy:
    """Every threshold is explicit and predeclared by the policy owner; none is a default.

    quality_mode "noninferiority": threshold = -quality_margin (largest tolerated regression);
    "superiority": threshold = +quality_margin (smallest improvement worth claiming).
    cost_ratio_max bounds cost-per-resolved ratio candidate/base (None = report only).
    """

    name: str
    quality_mode: str
    quality_margin: float
    confidence: float
    min_pairs: int
    max_excluded_fraction: float
    cost_ratio_max: float | None = None
    max_undefined_resample_fraction: float = 0.05
    schema: str = POLICY_SCHEMA
    # Predeclared, versioned (part of the digest) assumptions for the MDE shown with the gate:
    # discordance (single-seed) or task_concentration + effect_sd (repeated-seed). None = none
    # declared, so the MDE reads "unavailable" instead of using a guessed value.
    mde_assumptions: dict[str, float] | None = None

    def __post_init__(self) -> None:
        if self.schema != POLICY_SCHEMA:
            raise ValueError(f"unsupported policy schema {self.schema!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("name must be a non-blank string")
        if self.quality_mode not in ("noninferiority", "superiority"):
            raise ValueError("quality_mode must be 'noninferiority' or 'superiority'")
        for field, v in (("quality_margin", self.quality_margin), ("confidence", self.confidence),
                         ("max_excluded_fraction", self.max_excluded_fraction),
                         ("max_undefined_resample_fraction", self.max_undefined_resample_fraction),
                         ("cost_ratio_max", self.cost_ratio_max)):  # fmt: skip
            if v is None and field == "cost_ratio_max":
                continue
            if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
                raise ValueError(f"{field} must be a finite number (not bool/NaN/inf)")
        if isinstance(self.min_pairs, bool) or not isinstance(self.min_pairs, int):
            raise ValueError("min_pairs must be an integer")
        if not 0 <= self.quality_margin < 1 or not 0 < self.confidence < 1:
            raise ValueError("quality_margin in [0,1) and confidence in (0,1) required")
        if self.min_pairs < 1 or not 0 <= self.max_excluded_fraction <= 1:
            raise ValueError("min_pairs >= 1 and max_excluded_fraction in [0,1] required")
        if not 0 <= self.max_undefined_resample_fraction <= 1:
            raise ValueError("max_undefined_resample_fraction must be in [0,1]")
        if self.cost_ratio_max is not None and self.cost_ratio_max <= 0:
            raise ValueError("cost_ratio_max must be positive")
        if self.mde_assumptions is not None:
            a = self.mde_assumptions
            if not isinstance(a, dict) or not a or set(a) - MDE_KEYS:
                raise ValueError(
                    f"mde_assumptions must be a non-empty object within {sorted(MDE_KEYS)}"
                )
            for k, v in a.items():
                if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
                    raise ValueError(f"mde_assumptions.{k} must be a finite number")
            if "discordance" in a and not 0 < a["discordance"] <= 1:
                raise ValueError("mde_assumptions.discordance must be in (0,1]")
            if a.get("task_concentration", 1) <= 0 or a.get("effect_sd", 0) < 0:
                raise ValueError("task_concentration must be > 0 and effect_sd >= 0")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d["mde_assumptions"] is None:
            del d["mde_assumptions"]  # keeps the digest of every policy registered before F17
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GatePolicy":
        """Strict: exact schema, no unknown or missing keys (optional ones may be omitted)."""
        if not isinstance(data, Mapping):
            raise ValueError("policy must be an object")
        if data.get("schema") != POLICY_SCHEMA:
            raise ValueError(f"unsupported policy schema {data.get('schema')!r}")
        known = {f.name for f in fields(cls)}
        optional = {"cost_ratio_max", "max_undefined_resample_fraction", "mde_assumptions"}
        if unknown := sorted(set(data) - known):
            raise ValueError(f"unknown policy fields: {unknown}")
        if missing := sorted(known - optional - set(data)):
            raise ValueError(f"missing policy fields: {missing}")
        return cls(**data)

    @property
    def digest(self) -> str:
        return fingerprint(self.to_dict())

    @property
    def threshold(self) -> float:
        return (
            -self.quality_margin if self.quality_mode == "noninferiority" else self.quality_margin
        )


def quality_verdict(policy: GatePolicy, lower: float, upper: float) -> str:
    """Interval vs threshold: whole interval above => pass, whole below => fail, else unknown."""
    t = policy.threshold
    return PASS if lower > t else FAIL if upper < t else INCONCLUSIVE


def _cost_criterion(policy: GatePolicy, cost: Mapping[str, Any]) -> tuple[str, str]:
    if policy.cost_ratio_max is None:
        return "not_gated", "cost not gated by this policy"
    m = cost["metrics"]["cost_per_resolved_ratio"]
    if not cost["complete"]:
        return INCONCLUSIVE, "cost_data_incomplete"
    if not cost["validation"]["supported"]:
        return INCONCLUSIVE, "cost_interval_unvalidated: " + "; ".join(
            cost["validation"]["reasons"]
        )
    if m["estimate"] is None or m["ci"] is None:
        zero = ", ".join(f"{k}: {v}" for k, v in cost["undefined_reasons"].items())
        return INCONCLUSIVE, f"cost_per_resolved_undefined ({zero or 'zero cost'})"
    if m["undefined_resample_fraction"] > policy.max_undefined_resample_fraction:
        return INCONCLUSIVE, "cost_interval_unstable (many resamples had zero successes)"
    lo, hi = m["ci"]
    if lo > policy.cost_ratio_max:
        return FAIL, f"cost ratio CI [{lo:.3f}, {hi:.3f}] entirely above {policy.cost_ratio_max}"
    if hi <= policy.cost_ratio_max:
        return PASS, f"cost ratio CI [{lo:.3f}, {hi:.3f}] within {policy.cost_ratio_max}"
    return INCONCLUSIVE, f"cost ratio CI [{lo:.3f}, {hi:.3f}] straddles {policy.cost_ratio_max}"


def evaluate_gate(
    comparison: Mapping[str, Any], policy: GatePolicy, *, mde: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Deterministic verdict from a stored comparison and a policy. `mde` is passed through."""
    if comparison.get("schema") != COMPARISON_SCHEMA:
        raise ValueError("unsupported comparison schema")
    if comparison["confidence"] != policy.confidence:
        raise ValueError("comparison confidence differs from policy confidence; recompute")
    est, design, excl = comparison["estimate"], comparison["design"], comparison["exclusions"]
    guards: list[str] = []
    support = comparison["design_support"]
    guards += [f"design_unsupported: {r}" for r in support["reasons"]]
    lo, hi = est["ci"] or (float("-inf"), float("inf"))
    if design["n_tasks"] < policy.min_pairs:
        guards.append(f"insufficient_tasks: {design['n_tasks']} < {policy.min_pairs}")
    if excl["excluded_fraction"] > policy.max_excluded_fraction:
        guards.append(
            f"too_many_exclusions: {excl['excluded_fraction']:.3f} > {policy.max_excluded_fraction}"
        )
    q = quality_verdict(policy, lo, hi)
    c, c_reason = _cost_criterion(policy, comparison["cost"])
    q_reason = (
        f"{policy.quality_mode} threshold {policy.threshold:+.3f}; difference CI "
        f"[{lo:+.3f}, {hi:+.3f}] at {policy.confidence:.0%} ({est['method']})"
    )
    verdicts = [q] + ([] if c == "not_gated" else [c])
    if guards:
        verdict = INCONCLUSIVE
    elif FAIL in verdicts:
        verdict = FAIL
    elif all(v == PASS for v in verdicts):
        verdict = PASS
    else:
        verdict = INCONCLUSIVE
    reasons = [*guards, f"quality {q}: {q_reason}"]
    if c != "not_gated":
        reasons.append(f"cost {c}: {c_reason}")
    return {
        "schema": GATE_SCHEMA,
        "analysis_version": ANALYSIS_VERSION,
        "policy": policy.to_dict(),
        "policy_digest": policy.digest,
        "verdict": verdict,
        "reasons": reasons,
        "criteria": {"guards": guards or "ok", "quality": q, "cost": c},
        "evidence": {
            "matched_set_hash": comparison["matched_set_hash"],
            "n_tasks": design["n_tasks"],
            "n_pairs": design["n_pairs"],
            "excluded_fraction": excl["excluded_fraction"],
            "difference": est["difference"],
            "ci": est["ci"],
            "design_support": support,
            "method": est["method"],
            "cost_per_resolved_ratio": comparison["cost"]["metrics"]["cost_per_resolved_ratio"],
            "mde": dict(mde) if mde is not None else None,
        },
        "caveat": "Verdict is a rule over interval evidence under this policy, not proof of "
        "equivalence or superiority; one gate evaluation only (no sequential-peeking correction).",
    }


def check_gate(
    base_rows: Iterable[Mapping[str, Any]],
    candidate_rows: Iterable[Mapping[str, Any]],
    policy: GatePolicy,
    **compare_kwargs: Any,
) -> dict[str, Any]:
    """compare() at the policy's confidence, then evaluate_gate()."""
    cmp = compare(base_rows, candidate_rows, confidence=policy.confidence, **compare_kwargs)
    return {"comparison": cmp, "gate": evaluate_gate(cmp, policy)}


def simulate_gate(
    policy: GatePolicy,
    n_tasks: int,
    p_base: float,
    effect: float,
    discordance: float,
    *,
    n_sims: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """Verdict frequencies of the QUALITY criterion (single seed, Newcombe interval) under an
    assumed truth. Simulation only; cost and exclusions are not modelled."""
    cells = cell_probs(p_base, effect, discordance)
    rng = random.Random(seed)
    counts = {PASS: 0, FAIL: 0, INCONCLUSIVE: 0}
    for _ in range(n_sims):
        t = draw_table(rng, n_tasks, cells)
        _, lo, hi = newcombe_paired(t[0], t[1], t[2], t[3], policy.confidence)
        counts[
            INCONCLUSIVE
            if n_tasks < max(policy.min_pairs, MIN_TASKS_SINGLE_SEED)
            else quality_verdict(policy, lo, hi)
        ] += 1
    out: dict[str, Any] = {
        "kind": "simulation",
        "policy_digest": policy.digest,
        "n_sims": n_sims,
        "seed": seed,
        "assumptions": {
            "n_tasks": n_tasks,
            "p_base": p_base,
            "effect": effect,
            "discordance": discordance,
            "seeds_per_task": 1,
        },
        "verdict_rates": {},
        "mc_ci95": {},
    }
    for k, v in counts.items():
        out["verdict_rates"][k] = v / n_sims
        out["mc_ci95"][k] = list(wilson(v, n_sims, 0.95))
    return out
