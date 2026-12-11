"""Power / minimum-detectable-effect for the paired single-seed design (exact McNemar).

Assumptions are explicit arguments: n_tasks, baseline pass rate, true effect (candidate minus
base) AND discordance = P(exactly one arm resolves a task). Baseline rate alone is not enough.
"""

import math
import random
from typing import Any

from proving_ground.analysis.stats import cluster_t_interval, mcnemar_exact, wilson


def cell_probs(
    p_base: float, effect: float, discordance: float
) -> tuple[float, float, float, float]:
    """(both, base_only, cand_only, neither) probabilities; raises if infeasible."""
    p10, p01 = (discordance - effect) / 2, (discordance + effect) / 2
    p11, p00 = p_base - p10, 1 - p_base - p01
    cells = (p11, p10, p01, p00)
    if not 0 <= p_base <= 1 or min(cells) < -1e-12 or abs(sum(cells) - 1) > 1e-9:
        raise ValueError("infeasible (p_base, effect, discordance) combination")
    return tuple(max(0.0, x) for x in cells)  # type: ignore[return-value]


def discordance_from_correlation(p_base: float, p_cand: float, phi: float) -> float:
    """Discordance implied by a phi (Pearson) correlation between arms' per-task outcomes."""
    p11 = p_base * p_cand + phi * math.sqrt(p_base * (1 - p_base) * p_cand * (1 - p_cand))
    return p_base + p_cand - 2 * p11


def exact_power(
    n_tasks: int, p_base: float, effect: float, discordance: float, alpha: float = 0.05
) -> float:
    """Exact rejection probability of two-sided exact McNemar.

    The test depends only on the discordant counts (b, c), which are trinomial with cell
    probabilities (p10, p01, rest); the sum below is exact, not an approximation.
    """
    _, p10, p01, _ = cell_probs(p_base, effect, discordance)
    rest = max(0.0, 1 - p10 - p01)
    logs = [math.log(p) if p > 0 else None for p in (p10, p01, rest)]
    lf = [math.lgamma(i + 1) for i in range(n_tasks + 1)]
    total = 0.0
    for b in range(n_tasks + 1):
        for c in range(n_tasks - b + 1):
            if mcnemar_exact(b, c) > alpha:
                continue
            counts = (b, c, n_tasks - b - c)
            if any(k > 0 and lg is None for k, lg in zip(counts, logs, strict=True)):
                continue
            total += math.exp(
                lf[n_tasks]
                - sum(lf[k] for k in counts)
                + sum(k * lg for k, lg in zip(counts, logs, strict=True) if lg is not None)
            )
    return min(1.0, total)


def draw_table(rng: random.Random, n: int, cells: tuple[float, float, float, float]) -> list[int]:
    t = [0, 0, 0, 0]
    c1, c2, c3 = cells[0], cells[0] + cells[1], cells[0] + cells[1] + cells[2]
    for _ in range(n):
        u = rng.random()
        t[0 if u < c1 else 1 if u < c2 else 2 if u < c3 else 3] += 1
    return t


def simulate_power(
    n_tasks: int,
    p_base: float,
    effect: float,
    discordance: float,
    *,
    alpha: float = 0.05,
    n_sims: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """Monte Carlo rejection rate of exact McNemar. Labelled simulation, with MC uncertainty."""
    cells = cell_probs(p_base, effect, discordance)
    rng = random.Random(seed)
    rej = 0
    for _ in range(n_sims):
        t = draw_table(rng, n_tasks, cells)
        rej += mcnemar_exact(t[1], t[2]) <= alpha
    p = rej / n_sims
    lo, hi = wilson(rej, n_sims, 0.95)
    return {
        "kind": "simulation",
        "procedure": "mcnemar_exact_two_sided",
        "alpha": alpha,
        "assumptions": {
            "n_tasks": n_tasks,
            "p_base": p_base,
            "effect": effect,
            "discordance": discordance,
            "seeds_per_task": 1,
        },
        "n_sims": n_sims,
        "seed": seed,
        "rejection_rate": p,
        "mc_se": math.sqrt(p * (1 - p) / n_sims),
        "mc_ci95": [lo, hi],
    }


def mde(
    n_tasks: int,
    p_base: float,
    discordance: float,
    *,
    alpha: float = 0.05,
    power: float = 0.8,
    step: float = 0.005,
    method: str = "exact",
    n_sims: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """Smallest effect on a grid with power >= target (None if none feasible).

    Exact-test power is a sawtooth in the effect, so this is the first grid crossing, not a
    guarantee that every larger effect also reaches the target. method: "exact" | "simulation".
    """
    if method not in ("exact", "simulation"):
        raise ValueError("method must be 'exact' or 'simulation'")
    found: float | None = None
    found_power: float | None = None
    for i in range(1, int(1 / step) + 1):
        eff = round(i * step, 10)
        try:
            cell_probs(p_base, eff, discordance)
        except ValueError:
            break
        pw = (
            exact_power(n_tasks, p_base, eff, discordance, alpha)
            if method == "exact"
            else simulate_power(
                n_tasks, p_base, eff, discordance, alpha=alpha, n_sims=n_sims, seed=seed
            )["rejection_rate"]
        )
        if pw >= power:
            found, found_power = eff, pw
            break
    return {
        "kind": "exact_calculation" if method == "exact" else "simulation",
        "mde": found,
        "power_at_mde": found_power,
        "target_power": power,
        "alpha": alpha,
        "grid_step": step,
        "n_sims": n_sims if method == "simulation" else None,
        "seed": seed if method == "simulation" else None,
        "assumptions": {
            "n_tasks": n_tasks,
            "p_base": p_base,
            "discordance": discordance,
            "seeds_per_task": 1,
            "test": "mcnemar_exact_two_sided",
        },
        "note": "Valid for one seed per task and the stated discordance; a different discordance "
        "or repeated-seed cluster structure changes the MDE. Not evidence for equivalence.",
    }


def simulate_power_repeated_seed(
    n_tasks: int,
    seeds: int,
    p_base: float,
    effect: float,
    *,
    task_concentration: float,
    effect_sd: float,
    alpha: float = 0.05,
    n_sims: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Monte Carlo power of the repeated-seed primary procedure (task-cluster t interval).

    Assumed generative model (all stated in the output): base task pass probability
    p_t ~ Beta(p_base*k, (1-p_base)*k) with k = task_concentration (small k = heterogeneous,
    near-deterministic tasks); candidate p'_t = clip(p_t + effect + N(0, effect_sd)); each arm
    runs `seeds` independent Bernoulli trials per task. `effect` is the pre-clipping shift, so the
    realised mean difference is slightly smaller near the 0/1 boundaries. Rejection = the
    (1-alpha) interval excludes 0 and is not degenerate. Simulation only.
    """
    if n_tasks < 2 or seeds < 1 or task_concentration <= 0 or effect_sd < 0:
        raise ValueError("need n_tasks >= 2, seeds >= 1, task_concentration > 0, effect_sd >= 0")
    if not 0 < p_base < 1:
        raise ValueError("p_base must be in (0, 1)")
    rng = random.Random(seed)
    rej = 0
    for _ in range(n_sims):
        diffs = []
        for _ in range(n_tasks):
            p = rng.betavariate(p_base * task_concentration, (1 - p_base) * task_concentration)
            pc = min(1.0, max(0.0, p + effect + rng.gauss(0.0, effect_sd)))
            sb = sum(rng.random() < p for _ in range(seeds))
            sc = sum(rng.random() < pc for _ in range(seeds))
            diffs.append((sc - sb) / seeds)
        iv = cluster_t_interval(diffs, 1 - alpha)
        rej += (not iv["degenerate"]) and not (iv["lower"] <= 0 <= iv["upper"])  # type: ignore[operator]
    p = rej / n_sims
    lo, hi = wilson(rej, n_sims, 0.95)
    return {
        "kind": "simulation", "procedure": "task_cluster_t_interval", "alpha": alpha,
        "assumptions": {"n_tasks": n_tasks, "seeds_per_task": seeds, "p_base": p_base,
                        "effect": effect, "task_concentration": task_concentration,
                        "effect_sd": effect_sd},
        "n_sims": n_sims, "seed": seed, "rejection_rate": p,
        "mc_se": math.sqrt(p * (1 - p) / n_sims), "mc_ci95": [lo, hi],
    }  # fmt: skip


def mde_repeated_seed(
    n_tasks: int,
    seeds: int,
    p_base: float,
    *,
    task_concentration: float,
    effect_sd: float,
    alpha: float = 0.05,
    power: float = 0.8,
    step: float = 0.02,
    n_sims: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Smallest grid effect whose SIMULATED power >= target (first crossing; None if none up to 1).

    Same assumptions as simulate_power_repeated_seed; power at each grid point has Monte Carlo
    error (reported at the crossing), so treat the MDE as approximate to about one grid step.
    """
    found: float | None = None
    at: dict[str, Any] | None = None
    for i in range(1, int((1 - p_base) / step) + 1):
        eff = round(i * step, 10)
        r = simulate_power_repeated_seed(
            n_tasks, seeds, p_base, eff, task_concentration=task_concentration,
            effect_sd=effect_sd, alpha=alpha, n_sims=n_sims, seed=seed,
        )  # fmt: skip
        if r["rejection_rate"] >= power:
            found, at = eff, r
            break
    return {
        "kind": "simulation", "mde": found, "target_power": power, "alpha": alpha,
        "grid_step": step, "n_sims": n_sims, "seed": seed, "power_at_mde": at,
        "assumptions": {"n_tasks": n_tasks, "seeds_per_task": seeds, "p_base": p_base,
                        "task_concentration": task_concentration, "effect_sd": effect_sd},
        "note": "Depends strongly on task_concentration and effect_sd, which must be assumed or "
        "estimated from pilot data. Not evidence for equivalence.",
    }  # fmt: skip


def mde_for_comparison(
    comparison: dict[str, Any],
    *,
    discordance: float | None = None,
    task_concentration: float | None = None,
    effect_sd: float | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """MDE/sensitivity block for a comparison, with an explicit `status`.

    Single-seed design -> exact McNemar MDE (needs `discordance`). Repeated-seed design -> the
    clustered simulation MDE (needs `task_concentration` and `effect_sd`). A missing assumption
    gives status "unavailable" with a reason; a single-seed MDE is never substituted for a
    repeated-seed design. Baseline rate and size come from the comparison's base arm.
    """
    d, base = comparison["design"], comparison["base"]
    p_base = base["pass_rate"]
    n_tasks = d["n_tasks"]
    if type(n_tasks) is not int or n_tasks < 1:
        return {"status": "unavailable", "reason": "no_comparable_tasks"}
    if isinstance(p_base, bool) or not isinstance(p_base, int | float) or not math.isfinite(p_base):
        return {"status": "unavailable", "reason": "baseline_pass_rate_undefined"}
    if not 0 < p_base < 1:  # no variation to design a sensitivity analysis around
        return {"status": "unavailable", "reason": "baseline_pass_rate_on_boundary"}
    if d["single_seed_per_task"]:
        if discordance is None:
            return {"status": "unavailable", "reason": "assumption_required: discordance"}
        try:
            r = mde(n_tasks, p_base, discordance, **kwargs)
        except ValueError as exc:
            return {"status": "unavailable", "reason": f"assumptions_infeasible: {exc}"}
        return {"status": "available", "design": "single_seed_exact_mcnemar", "result": r}
    if task_concentration is None or effect_sd is None:
        return {"status": "unavailable",
                "reason": "assumption_required: task_concentration and effect_sd"}  # fmt: skip
    if not d["seeds_per_task"] or min(d["seeds_per_task"]) < 1:
        return {"status": "unavailable", "reason": "no_seeds_per_task"}
    try:
        r = mde_repeated_seed(
            n_tasks, d["seeds_per_task"][0], p_base,
            task_concentration=task_concentration, effect_sd=effect_sd, **kwargs,
        )  # fmt: skip
    except ValueError as exc:
        return {"status": "unavailable", "reason": f"assumptions_infeasible: {exc}"}
    note = d["seeds_per_task"][0] != d["seeds_per_task"][1]
    return {"status": "available", "design": "repeated_seed_cluster_simulation", "result": r,
            "unbalanced_seeds_approximated_with_min": note}  # fmt: skip
