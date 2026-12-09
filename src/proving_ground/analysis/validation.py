"""Reproducible SIMULATION checks of the statistics (Gate C evidence; not observed agent data).

Run: python -m proving_ground.analysis.validation  (prints JSON; ~1 minute, stdlib only).
"""

import json
import math
import random
from typing import Any

from proving_ground.analysis.compare import compare_paired
from proving_ground.analysis.power import cell_probs, draw_table, exact_power, mde, simulate_power
from proving_ground.analysis.rows import pair_rows
from proving_ground.analysis.stats import newcombe_paired, wilson

SEED = 20261209


def _rate(k: int, n: int) -> dict[str, Any]:
    return {"rate": k / n, "mc_se": math.sqrt(k / n * (1 - k / n) / n), "wilson95": wilson(k, n)}


def newcombe_coverage(n_tasks: int, p_base: float, effect: float, disc: float, conf: float,
                      n_sims: int) -> dict[str, Any]:  # fmt: skip
    cells = cell_probs(p_base, effect, disc)
    rng = random.Random(SEED)
    hit = 0
    for _ in range(n_sims):
        t = draw_table(rng, n_tasks, cells)
        _, lo, hi = newcombe_paired(t[0], t[1], t[2], t[3], conf)
        hit += lo <= effect <= hi
    return {"kind": "simulation", "procedure": "newcombe_paired", "n_tasks": n_tasks,
            "effect": effect, "discordance": disc, "nominal": conf, "n_sims": n_sims,
            "seed": SEED, "coverage": _rate(hit, n_sims)}  # fmt: skip


def bootstrap_coverage(n_tasks: int, seeds: int, effect: float, conf: float, n_sims: int,
                       resamples: int) -> dict[str, Any]:  # fmt: skip
    """Task-level heterogeneity p_t ~ U(.2,.8); candidate p_t + effect; independent seeds."""
    rng = random.Random(SEED)
    hit = 0
    for _ in range(n_sims):
        base, cand = [], []
        for i in range(n_tasks):
            p = rng.uniform(0.2, 0.8)
            for s in range(seeds):
                common = {"seed": s, "status": "completed", "environment": "e", "budgets": {}}
                base.append({"task_hash": f"t{i}", "resolved": rng.random() < p, **common})
                cand.append({"task_hash": f"t{i}", "resolved": rng.random() < p + effect, **common})
        r = compare_paired(pair_rows(base, cand), confidence=conf, bootstrap_resamples=resamples,
                           bootstrap_seed=rng.randrange(2**31))  # fmt: skip
        lo, hi = r["estimate"]["ci"]
        hit += lo <= effect <= hi
    return {"kind": "simulation", "procedure": "paired_cluster_bootstrap_percentile",
            "n_tasks": n_tasks, "seeds_per_task": seeds, "effect": effect, "nominal": conf,
            "n_sims": n_sims, "bootstrap_resamples": resamples, "seed": SEED,
            "coverage": _rate(hit, n_sims)}  # fmt: skip


def main() -> None:
    out: dict[str, Any] = {"analysis": "pg-analysis/1 simulation validation", "seed": SEED}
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
    out["newcombe_coverage"] = [
        newcombe_coverage(50, 0.5, e, 0.3, 0.9, 4000) for e in (0.0, 0.1)
    ] + [newcombe_coverage(25, 0.7, 0.0, 0.2, 0.9, 4000)]
    out["cluster_bootstrap_coverage"] = [
        bootstrap_coverage(40, 3, e, 0.9, 400, 400) for e in (0.0, 0.1)
    ]
    out["mde_table"] = [
        {"n_tasks": n, "p_base": 0.5, "discordance": d,
         "mde_exact": mde(n, 0.5, d, step=0.005)["mde"]}
        for n in (25, 50, 100, 200) for d in (0.2, 0.3, 0.4)
    ]  # fmt: skip
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
