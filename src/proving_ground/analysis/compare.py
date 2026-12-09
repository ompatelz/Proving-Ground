"""Paired base-vs-candidate comparison over task/seed result rows."""

import random
from collections.abc import Iterable, Mapping
from typing import Any

from proving_ground.analysis.rows import PairedSet, pair_rows
from proving_ground.analysis.stats import (
    cluster_t_interval,
    expanded_percentile_interval,
    mcnemar_exact,
    newcombe_paired,
    wilson,
)
from proving_ground.analysis.validity import cost_support, design_support

ANALYSIS_VERSION = "pg-analysis/1"
COMPARISON_SCHEMA = "pg-comparison/1"
METRICS = (
    "quality_diff",
    "cost_per_trial_base",
    "cost_per_trial_candidate",
    "cost_per_trial_diff",
    "cost_per_resolved_base",
    "cost_per_resolved_candidate",
    "cost_per_resolved_ratio",
)
# per-task aggregate: n, base_resolved, cand_resolved, then cost-complete subset:
# nc, base_resolved_c, cand_resolved_c, base_cost, cand_cost
Agg = tuple[int, int, int, int, int, int, float, float]


def _metrics(aggs: list[Agg]) -> dict[str, float | None]:
    q = sum((a[2] - a[1]) / a[0] for a in aggs) / len(aggs)
    nc, rb, rc = sum(a[3] for a in aggs), sum(a[4] for a in aggs), sum(a[5] for a in aggs)
    cb, cc = sum(a[6] for a in aggs), sum(a[7] for a in aggs)
    out: dict[str, float | None] = dict.fromkeys(METRICS)
    out["quality_diff"] = q
    if nc:
        out["cost_per_trial_base"], out["cost_per_trial_candidate"] = cb / nc, cc / nc
        out["cost_per_trial_diff"] = (cc - cb) / nc
    # cost per resolved is undefined (None), never inf/0, when there are no successes
    out["cost_per_resolved_base"] = cb / rb if nc and rb else None
    out["cost_per_resolved_candidate"] = cc / rc if nc and rc else None
    b, c = out["cost_per_resolved_base"], out["cost_per_resolved_candidate"]
    out["cost_per_resolved_ratio"] = c / b if b and c is not None else None
    return out


def _arm(k: int, n: int, confidence: float, independent: bool) -> dict[str, Any]:
    # Wilson assumes independent trials: only emitted for one seed per task, else null.
    lo, hi = wilson(k, n, confidence)
    return {
        "n_pairs": n,
        "resolved": k,
        "pass_rate": k / n if n else None,
        "wilson_ci": [lo, hi] if independent else None,
    }


def compare_paired(
    paired: PairedSet,
    *,
    confidence: float,
    bootstrap_resamples: int = 10_000,
    bootstrap_seed: int = 0,
) -> dict[str, Any]:
    """Pure comparison of a validated PairedSet. Deterministic given inputs and bootstrap_seed."""
    if not paired.pairs:
        raise ValueError("no comparable pairs after exclusions")
    if bootstrap_resamples < 100:
        raise ValueError("bootstrap_resamples must be >= 100")
    by_task: dict[str, list[Any]] = {}
    for p in paired.pairs:
        by_task.setdefault(p.base.task_hash, []).append(p)
    tasks = sorted(by_task)
    aggs: list[Agg] = []
    detail: list[dict[str, Any]] = []
    table = {"both": 0, "base_only": 0, "candidate_only": 0, "neither": 0}
    n_cost_missing = 0
    for t in tasks:
        ps = by_task[t]
        sb, sc = sum(bool(p.base.resolved) for p in ps), sum(bool(p.candidate.resolved) for p in ps)
        cp = [p for p in ps if p.base.cost_usd is not None and p.candidate.cost_usd is not None]
        n_cost_missing += len(ps) - len(cp)
        aggs.append(
            (
                len(ps),
                sb,
                sc,
                len(cp),
                sum(bool(p.base.resolved) for p in cp),
                sum(bool(p.candidate.resolved) for p in cp),
                sum(p.base.cost_usd or 0.0 for p in cp),
                sum(p.candidate.cost_usd or 0.0 for p in cp),
            )
        )
        for p in ps:
            key = (
                ("both" if p.candidate.resolved else "base_only")
                if p.base.resolved
                else ("candidate_only" if p.candidate.resolved else "neither")
            )
            table[key] += 1
        d = sc / len(ps) - sb / len(ps)
        detail.append(
            {
                "task_hash": t,
                "n_pairs": len(ps),
                "base_resolved": sb,
                "candidate_resolved": sc,
                "change": "improved" if d > 0 else "regressed" if d < 0 else "unchanged",
                "base_trial_ids": [p.base.trial_id for p in ps if p.base.trial_id],
                "candidate_trial_ids": [p.candidate.trial_id for p in ps if p.candidate.trial_id],
            }
        )
    n_pairs = len(paired.pairs)
    single_seed = all(a[0] == 1 for a in aggs)
    point = _metrics(aggs)

    rng = random.Random(bootstrap_seed)
    draws: dict[str, list[float]] = {m: [] for m in METRICS}
    idx_range = range(len(aggs))
    for _ in range(bootstrap_resamples):
        m = _metrics([aggs[i] for i in rng.choices(idx_range, k=len(aggs))])
        for k, v in m.items():
            if v is not None:
                draws[k].append(v)
    boot: dict[str, Any] = {}
    for k in METRICS:
        ok = len(draws[k])
        boot[k] = {
            "estimate": point[k],
            "ci": list(expanded_percentile_interval(draws[k], confidence, len(aggs)))
            if ok > 1 and len(aggs) > 1
            else None,
            "undefined_resample_fraction": 1 - ok / bootstrap_resamples,
        }

    q_boot = boot["quality_diff"]["ci"]
    if single_seed:
        diff, lo, hi = newcombe_paired(
            table["both"],
            table["base_only"],
            table["candidate_only"],
            table["neither"],
            confidence,
            continuity=True,
        )
        estimate = {
            "method": "mcnemar_exact+newcombe_paired_cc",
            "difference": diff,
            "ci": [lo, hi],
            "p_value_two_sided": mcnemar_exact(table["base_only"], table["candidate_only"]),
        }
    else:
        # Primary: Student-t on per-task differences (task = cluster). The percentile bootstrap
        # under-covered at small n in simulation, so it is descriptive only (docs/STATS.md).
        iv = (
            cluster_t_interval([(a[2] - a[1]) / a[0] for a in aggs], confidence)
            if len(aggs) > 1
            else None
        )
        estimate = {
            "method": "task_cluster_t_interval",
            "difference": point["quality_diff"],
            "ci": [iv["lower"], iv["upper"]] if iv else None,
            "p_value_two_sided": None,
            "interval_degenerate": bool(iv and iv["degenerate"]),
        }
    estimate["confidence"] = confidence
    estimate["bootstrap_ci_secondary"] = q_boot
    estimate["bootstrap_ci_degenerate"] = bool(q_boot and q_boot[0] == q_boot[1])
    estimate["bootstrap_ci_role"] = "descriptive_only_not_validated_for_gating"

    n_base, n_cand = sum(a[1] for a in aggs), sum(a[2] for a in aggs)
    n_cost = sum(a[3] for a in aggs)
    cost: dict[str, Any] = {
        "n_pairs_with_cost": n_cost,
        "n_pairs_cost_missing": n_cost_missing,
        "complete": n_cost_missing == 0,
        "metrics": {k: boot[k] for k in METRICS[1:]},
        "interval_method": "task_cluster_expanded_percentile_bootstrap",
        "conditioning": "zero-success resamples dropped; see undefined_resample_fraction",
        "undefined_reasons": {
            arm: "zero_successes"
            for arm, v in (
                ("base", point["cost_per_resolved_base"]),
                ("candidate", point["cost_per_resolved_candidate"]),
            )
            if v is None and n_cost
        },
    }
    cost["validation"] = cost_support(cost, len(tasks), (n_base, n_cand), confidence)
    design = {
        "n_tasks": len(tasks),
        "n_pairs": n_pairs,
        "single_seed_per_task": single_seed,
        "seeds_per_task": [min(a[0] for a in aggs), max(a[0] for a in aggs)],
    }
    return {
        "schema": COMPARISON_SCHEMA,
        "analysis_version": ANALYSIS_VERSION,
        "kind": "observed",
        "confidence": confidence,
        "matched_set_hash": paired.matched_set_hash,
        "design": design,
        "design_support": design_support(design, estimate),
        "exclusions": {
            "n_expected_pairs": paired.n_expected,
            "n_excluded": len(paired.exclusions),
            "excluded_fraction": len(paired.exclusions) / paired.n_expected,
            "items": paired.exclusions,
        },
        "base": _arm(n_base, n_pairs, confidence, single_seed),
        "candidate": _arm(n_cand, n_pairs, confidence, single_seed),
        "wilson_note": "Wilson assumes independent trials; null when tasks have repeated seeds",
        "paired_table": table,
        "estimate": estimate,
        "bootstrap": {"resamples": bootstrap_resamples, "seed": bootstrap_seed, "unit": "task"},
        "cost": cost,
        "flips": {
            "improved": sum(d["change"] == "improved" for d in detail),
            "regressed": sum(d["change"] == "regressed" for d in detail),
            "unchanged": sum(d["change"] == "unchanged" for d in detail),
        },
        "tasks": detail,
    }


def compare(
    base_rows: Iterable[Mapping[str, Any]],
    candidate_rows: Iterable[Mapping[str, Any]],
    *,
    confidence: float,
    bootstrap_resamples: int = 10_000,
    bootstrap_seed: int = 0,
    infra_policy: str = "exclude",
    unmatched: str = "error",
    flaky_tasks: Iterable[str] = (),
    flaky_policy: str = "include",
) -> dict[str, Any]:
    """Validate + pair + compare. Raises AnalysisInputError on non-comparable inputs."""
    paired = pair_rows(
        base_rows,
        candidate_rows,
        infra_policy=infra_policy,
        unmatched=unmatched,
        flaky_tasks=flaky_tasks,
        flaky_policy=flaky_policy,
    )
    return compare_paired(
        paired,
        confidence=confidence,
        bootstrap_resamples=bootstrap_resamples,
        bootstrap_seed=bootstrap_seed,
    )
