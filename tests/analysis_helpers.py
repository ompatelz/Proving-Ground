from typing import Any


def row(task: str, seed: int, resolved: bool | None, *, status: str = "completed",
        cost: float | None = 1.0, env: str = "img1", budgets: dict[str, Any] | None = None,
        trial_id: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"task_hash": task, "seed": seed, "status": status, "resolved": resolved,
            "cost_usd": cost, "environment": env, "budgets": budgets or {"usd": 1},
            "trial_id": trial_id}  # fmt: skip


def arms(table: dict[str, int], *, base_cost: float = 1.0, cand_cost: float = 1.0,
         ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:  # fmt: skip
    """One seed per task from a 2x2 table {both, base_only, candidate_only, neither}."""
    base: list[dict[str, Any]] = []
    cand: list[dict[str, Any]] = []
    i = 0
    for key, (b, c) in {"both": (1, 1), "base_only": (1, 0), "candidate_only": (0, 1),
                        "neither": (0, 0)}.items():  # fmt: skip
        for _ in range(table.get(key, 0)):
            base.append(row(f"t{i:03d}", 0, bool(b), cost=base_cost))
            cand.append(row(f"t{i:03d}", 0, bool(c), cost=cand_cost))
            i += 1
    return base, cand
