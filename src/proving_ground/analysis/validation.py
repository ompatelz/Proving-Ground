"""Reproducible SIMULATION checks of the statistics (Gate C evidence; not observed agent data).

Run: python -m proving_ground.analysis.validation [--full]  (prints JSON; stdlib only).
Default ~3 min (McNemar, continuity-corrected Newcombe, task-cluster t, degenerate guard, MDE);
--full adds the bootstrap-based cost-ratio and descriptive quality-bootstrap coverage (~15 min).
Every row states n_sims and the Monte Carlo SE of the coverage estimate.
"""

import json
import math
import random
import sys
from typing import Any

from proving_ground.analysis.power import (
    cell_probs,
    draw_table,
    exact_power,
    mde,
    mde_repeated_seed,
    simulate_power,
)
from proving_ground.analysis.stats import (
    cluster_t_interval,
    expanded_percentile_interval,
    newcombe_paired,
    percentile_interval,
    wilson,
)

SEED = 20261209
CONF = 0.9


def _rate(k: int, n: int) -> dict[str, Any]:
    p = k / n
    return {"rate": p, "mc_se": math.sqrt(p * (1 - p) / n), "wilson95": list(wilson(k, n))}


def newcombe_coverage(n_tasks: int, p_base: float, effect: float, disc: float, n_sims: int,
                      continuity: bool = True) -> dict[str, Any] | None:  # fmt: skip
    try:
        cells = cell_probs(p_base, effect, disc)
    except ValueError:
        return None
    rng = random.Random(SEED)
    hit = 0
    for _ in range(n_sims):
        t = draw_table(rng, n_tasks, cells)
        _, lo, hi = newcombe_paired(t[0], t[1], t[2], t[3], CONF, continuity=continuity)
        hit += lo <= effect <= hi
    return {"kind": "simulation", "procedure": "newcombe_paired" + ("_cc" if continuity else ""),
            "n_tasks": n_tasks, "p_base": p_base, "effect": effect, "discordance": disc,
            "nominal": CONF, "n_sims": n_sims, "seed": SEED,
            "coverage": _rate(hit, n_sims)}  # fmt: skip


def _task(scenario: str, effect: float, rng: random.Random) -> tuple[float, float]:
    """(base task pass prob, candidate task pass prob) under a named heterogeneity scenario."""
    e = 0.0
    if scenario == "interior":
        p = rng.uniform(0.2, 0.8)
    elif scenario == "boundary":  # mostly near-deterministic tasks
        p = rng.choice([0.02, 0.05, 0.95, 0.98]) if rng.random() < 0.8 else rng.uniform(0.2, 0.8)
    elif scenario == "bimodal":
        p = rng.betavariate(0.3, 0.3)
    elif scenario == "hetero_effect":  # task-specific effects, mean `effect`
        p, e = rng.uniform(0.2, 0.8), rng.gauss(0, 0.2)
    elif scenario == "mostly_zero":  # 85% of tasks unsolvable
        p = 0.0 if rng.random() < 0.85 else rng.uniform(0.3, 0.9)
    else:
        raise ValueError(scenario)
    return p, min(1.0, max(0.0, p + effect + e))


def _truth(scenario: str, effect: float) -> float:
    rng = random.Random(1)
    return (
        sum((lambda t: t[1] - t[0])(_task(scenario, effect, rng)) for _ in range(200_000)) / 200_000
    )


def cluster_coverage(scenario: str, effect: float, n_tasks: int, seeds: int, n_sims: int,
                     bootstrap_resamples: int = 0) -> dict[str, Any]:  # fmt: skip
    """Coverage of the task-cluster t interval (primary) and, if asked, the descriptive
    percentile / expanded-percentile bootstrap intervals, for the true mean task difference."""
    rng = random.Random(SEED)
    truth = _truth(scenario, effect)
    hit = {"t": 0, "bootstrap_percentile": 0, "bootstrap_expanded": 0}
    degenerate = 0
    for _ in range(n_sims):
        d = []
        for _ in range(n_tasks):
            p, pc = _task(scenario, effect, rng)
            sb = sum(rng.random() < p for _ in range(seeds))
            sc = sum(rng.random() < pc for _ in range(seeds))
            d.append((sc - sb) / seeds)
        iv = cluster_t_interval(d, CONF)
        degenerate += bool(iv["degenerate"])
        hit["t"] += iv["lower"] <= truth <= iv["upper"]  # type: ignore[operator]
        if bootstrap_resamples:
            bs = [sum(rng.choices(d, k=n_tasks)) / n_tasks for _ in range(bootstrap_resamples)]
            lo, hi = percentile_interval(bs, CONF)
            hit["bootstrap_percentile"] += lo <= truth <= hi
            lo, hi = expanded_percentile_interval(bs, CONF, n_tasks)
            hit["bootstrap_expanded"] += lo <= truth <= hi
    keys = ["t"] + (["bootstrap_percentile", "bootstrap_expanded"] if bootstrap_resamples else [])
    return {"kind": "simulation", "scenario": scenario, "effect": effect, "true_mean_diff": truth,
            "n_tasks": n_tasks, "seeds_per_task": seeds, "nominal": CONF, "n_sims": n_sims,
            "bootstrap_resamples": bootstrap_resamples or None, "seed": SEED,
            "degenerate_fraction": degenerate / n_sims,
            "coverage": {k: _rate(hit[k], n_sims) for k in keys}}  # fmt: skip


def degenerate_guard_coverage(n_tasks: int, n_sims: int) -> dict[str, Any]:
    """Rare real effects: 97% of tasks identical (diff 0), 3% have diff +0.6 (truth 0.018).
    Most small samples then show all-zero differences; the zero-event bound must still cover."""
    rng = random.Random(SEED)
    truth = 0.03 * 0.6
    hit = degen = 0
    for _ in range(n_sims):
        d = [0.6 if rng.random() < 0.03 else 0.0 for _ in range(n_tasks)]
        iv = cluster_t_interval(d, CONF)
        degen += bool(iv["degenerate"])
        hit += iv["lower"] <= truth <= iv["upper"]  # type: ignore[operator]
    return {"kind": "simulation", "scenario": "sparse_effect", "true_mean_diff": truth,
            "n_tasks": n_tasks, "nominal": CONF, "n_sims": n_sims, "seed": SEED,
            "degenerate_fraction": degen / n_sims, "coverage": _rate(hit, n_sims)}  # fmt: skip


def cost_ratio_coverage(p_mean: float, n_tasks: int, seeds: int, n_sims: int,
                        resamples: int = 300, ratio: float = 1.25) -> dict[str, Any]:  # fmt: skip
    """Cost-per-resolved ratio (candidate/base, true value `ratio`, equal pass rates): coverage of
    the plain and expanded percentile bootstrap, conditioned on a defined point estimate, plus
    how often the point estimate / resamples were undefined (zero successes)."""
    rng = random.Random(SEED)
    kap = 4.0  # Beta(kap*p, kap*(1-p)) task heterogeneity; trial cost ~ lognormal(sigma .5)
    hit = {"percentile": 0, "expanded": 0}
    undef_point, undef_rs, resolved_total = 0, [], 0.0
    for _ in range(n_sims):
        tasks = []
        for _ in range(n_tasks):
            p = rng.betavariate(kap * p_mean, kap * (1 - p_mean))
            cb = cc = 0.0
            rb = rc = 0
            for _ in range(seeds):
                cb += rng.lognormvariate(-0.125, 0.5)
                cc += ratio * rng.lognormvariate(-0.125, 0.5)
                rb += rng.random() < p
                rc += rng.random() < p
            tasks.append((cb, cc, rb, rc))

        def stat(ts: list[tuple[float, float, int, int]]) -> float | None:
            cb, cc = sum(t[0] for t in ts), sum(t[1] for t in ts)
            rb, rc = sum(t[2] for t in ts), sum(t[3] for t in ts)
            return (cc / rc) / (cb / rb) if rb and rc else None

        point = stat(tasks)
        if point is None:
            undef_point += 1
            continue
        resolved_total += sum(t[2] for t in tasks)
        draws = [
            v for _ in range(resamples) if (v := stat(rng.choices(tasks, k=n_tasks))) is not None
        ]
        undef_rs.append(1 - len(draws) / resamples)
        lo, hi = percentile_interval(draws, CONF)
        hit["percentile"] += lo <= ratio <= hi
        lo, hi = expanded_percentile_interval(draws, CONF, n_tasks)
        hit["expanded"] += lo <= ratio <= hi
    m = n_sims - undef_point
    return {"kind": "simulation", "procedure": "cost_per_resolved_ratio_bootstrap",
            "p_mean": p_mean, "n_tasks": n_tasks, "seeds_per_task": seeds, "true_ratio": ratio,
            "n_sims": n_sims, "n_defined": m, "resamples": resamples, "seed": SEED,
            "mean_resolved_base_trials": resolved_total / m if m else None,
            "point_undefined_fraction": undef_point / n_sims,
            "mean_undefined_resample_fraction": sum(undef_rs) / len(undef_rs) if undef_rs else None,
            "coverage": {k: _rate(v, m) for k, v in hit.items()} if m else None}  # fmt: skip


def main() -> None:
    full = "--full" in sys.argv
    out: dict[str, Any] = {"analysis": "pg-analysis/1 simulation validation", "seed": SEED,
                           "nominal": CONF, "full": full}  # fmt: skip
    out["mcnemar_null_fpr"] = [
        {**simulate_power(n, 0.5, 0.0, 0.3, alpha=0.05, n_sims=4000, seed=SEED),
         "exact_rejection_probability": exact_power(n, 0.5, 0.0, 0.3)}
        for n in (25, 50, 100)
    ]  # fmt: skip
    out["mcnemar_power_vs_exact"] = [
        {**simulate_power(50, 0.5, e, 0.3, n_sims=4000, seed=SEED),
         "exact_power": exact_power(50, 0.5, e, 0.3)}
        for e in (0.1, 0.2, 0.3)
    ]  # fmt: skip
    grid = [(n, pb, e, d) for n in (10, 20, 50) for pb in (0.1, 0.5, 0.9)
            for d in (0.05, 0.2, 0.4) for e in (0.0, 0.1)]  # fmt: skip
    rows = (newcombe_coverage(*g, n_sims=5000) for g in grid)
    out["newcombe_cc_coverage"] = [r for r in rows if r]
    out["newcombe_plain_coverage_boundary_reference"] = [
        r for g in [(20, 0.1, 0.0, 0.2), (20, 0.9, 0.0, 0.2), (50, 0.1, 0.0, 0.2)]
        if (r := newcombe_coverage(*g, n_sims=5000, continuity=False))
    ]  # fmt: skip
    out["cluster_t_coverage"] = [
        cluster_coverage(s, e, n, 3, 4000)
        for s in ("interior", "boundary", "bimodal", "hetero_effect", "mostly_zero")
        for e in (0.0, 0.1) for n in (10, 20, 40, 80)
    ]  # fmt: skip
    out["degenerate_guard"] = [degenerate_guard_coverage(n, 4000) for n in (10, 20, 40)]
    out["mde_exact_single_seed"] = [
        {"n_tasks": n, "p_base": 0.5, "discordance": d, "mde": mde(n, 0.5, d, step=0.005)["mde"]}
        for n in (25, 50, 100, 200) for d in (0.2, 0.3, 0.4)
    ]  # fmt: skip
    out["mde_repeated_seed_simulation"] = [
        mde_repeated_seed(n, 3, 0.5, task_concentration=k, effect_sd=0.1, n_sims=500, seed=SEED)
        for n in (30, 60) for k in (1.0, 4.0)
    ]  # fmt: skip
    if full:
        out["quality_bootstrap_descriptive_coverage"] = [
            cluster_coverage(s, e, n, 3, 1000, 300)
            for s in ("interior", "boundary", "mostly_zero")
            for e in (0.0, 0.1) for n in (10, 20, 40)
        ]  # fmt: skip
        out["cost_ratio_coverage"] = [
            cost_ratio_coverage(p, n, k, 1000)
            for p in (0.5, 0.2, 0.05) for n, k in ((20, 1), (40, 1), (40, 3))
        ]  # fmt: skip
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
