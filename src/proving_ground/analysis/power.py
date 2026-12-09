"""Power / minimum-detectable-effect for the paired single-seed design (exact McNemar).

Assumptions are explicit arguments: n_tasks, baseline pass rate, true effect (candidate minus
base) AND discordance = P(exactly one arm resolves a task). Baseline rate alone is not enough.
"""

import math
import random
from typing import Any

from proving_ground.analysis.stats import mcnemar_exact, wilson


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
