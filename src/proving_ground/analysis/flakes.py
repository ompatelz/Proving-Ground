"""Deterministic flake / consistency summaries from repeated result rows."""

from collections.abc import Iterable, Mapping
from typing import Any

from proving_ground.analysis.rows import normalize_rows
from proving_ground.analysis.stats import wilson


def consistency_summary(
    rows: Iterable[Mapping[str, Any]], confidence: float = 0.95
) -> dict[str, Any]:
    """Summarise outcome consistency. Duplicate (task, seed) rows are allowed here and mean
    repeated scoring of the same trial: disagreement among them is `scoring_flaky`. Disagreement
    across seeds of a task is `seed_variable` (agent non-determinism, not scorer unreliability).
    Rows without an agent outcome (infra etc.) are counted and skipped.
    """
    cells: dict[tuple[str, int], list[bool]] = {}
    skipped = 0
    for t in normalize_rows(rows):
        if t.resolved is None:
            skipped += 1
        else:
            cells.setdefault(t.key, []).append(t.resolved)
    tasks: dict[str, dict[int, list[bool]]] = {}
    for (task, seed), obs in cells.items():
        tasks.setdefault(task, {})[seed] = obs
    per_task: list[dict[str, Any]] = []
    for task in sorted(tasks):
        seeds = tasks[task]
        flaky_seeds = sorted(s for s, o in seeds.items() if len(set(o)) > 1)
        seed_out = {s: sum(o) * 2 > len(o) for s, o in seeds.items() if s not in flaky_seeds}
        n = sum(len(o) for o in seeds.values())
        k = sum(sum(o) for o in seeds.values())
        p = k / n
        per_task.append(
            {
                "task_hash": task,
                "n_observations": n,
                "n_resolved": k,
                "pass_rate": p,
                "consistency": max(p, 1 - p),
                "label": "always_pass" if p == 1 else "always_fail" if p == 0 else "mixed",
                "scoring_flaky_seeds": flaky_seeds,
                "seed_variable": len(set(seed_out.values())) > 1,
            }
        )
    rescored = [c for c in cells.values() if len(c) > 1]
    n_flaky_cells = sum(len(set(c)) > 1 for c in rescored)
    multi = [t for t in per_task if len(tasks[t["task_hash"]]) > 1]
    n_var = sum(t["seed_variable"] for t in multi)
    return {
        "schema": "pg-consistency/1",
        "kind": "observed",
        "skipped_non_agent_rows": skipped,
        "scoring": {
            "n_rescored_trials": len(rescored),
            "n_flaky_trials": n_flaky_cells,
            "flaky_rate": n_flaky_cells / len(rescored) if rescored else None,
            "flaky_rate_wilson_ci": list(wilson(n_flaky_cells, len(rescored), confidence)),
            "flaky_tasks": sorted({t["task_hash"] for t in per_task if t["scoring_flaky_seeds"]}),
        },
        "seeds": {
            "n_multi_seed_tasks": len(multi),
            "n_seed_variable": n_var,
            "seed_variable_rate": n_var / len(multi) if multi else None,
            "seed_variable_wilson_ci": list(wilson(n_var, len(multi), confidence)),
            "mean_consistency": sum(t["consistency"] for t in per_task) / len(per_task)
            if per_task
            else None,
        },
        "tasks": per_task,
    }
