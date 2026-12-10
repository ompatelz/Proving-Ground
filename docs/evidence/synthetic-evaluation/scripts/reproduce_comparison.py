"""Recompute the stored comparison from the exported analysis_rows only (no API, no database).

Usage: uv run python reproduce_comparison.py --raw ../raw
Check A reproduces the stored analysis with the original parameters.
Check B recomputes the paired table, rates, difference and flips.
Exit 0 only if every check passes.
"""

import argparse
import json
from collections import defaultdict
from copy import deepcopy
from pathlib import Path

from proving_ground import analysis


# B: independent stdlib computation (agent-side trials only; no infra exclusions in this run)
def by_key(rows):
    return {
        (r["task_hash"], r["seed"]): r["resolved"]
        for r in rows
        if r["status"] in analysis.rows.AGENT_STATUSES
    }


def reproduce(stored: dict, base_rows: list[dict], candidate_rows: list[dict]) -> dict:
    recorded = stored["analysis"]
    bootstrap = recorded["bootstrap"]
    recomputed = analysis.compare(
        base_rows,
        candidate_rows,
        confidence=stored["estimate"]["level"],
        bootstrap_resamples=bootstrap["resamples"],
        bootstrap_seed=bootstrap["seed"],
    )
    base, candidate = by_key(base_rows), by_key(candidate_rows)
    keys = sorted(base.keys() & candidate.keys())
    table = {"both": 0, "only_base": 0, "only_candidate": 0, "neither": 0}
    cell = {
        (True, True): "both",
        (True, False): "only_base",
        (False, True): "only_candidate",
        (False, False): "neither",
    }
    per_task = defaultdict(lambda: [0, 0, 0])  # pairs, base wins, candidate wins
    for task, seed in keys:
        key = task, seed
        table[cell[base[key], candidate[key]]] += 1
        per_task[task][0] += 1
        per_task[task][1] += base[key]
        per_task[task][2] += candidate[key]
    diff = sum((c - b) / n for n, b, c in per_task.values()) / len(per_task)
    flips = sum(b != c for _, b, c in per_task.values())
    return {
        "checks": {
            "library_recompute_equals_stored_analysis": (
                json.dumps(recomputed, sort_keys=True) == json.dumps(recorded, sort_keys=True)
            ),
            "matched_set_hash_equal": recomputed["matched_set_hash"] == stored["matched_set_hash"],
            "paired_table_equal": table == stored["table"],
            "n_pairs_equal": len(keys) == stored["n_pairs"],
            "task_mean_difference_equal": abs(diff - stored["estimate"]["diff"]) < 1e-12,
            "flipped_task_count_equal": flips == len(stored["flips"]),
        },
        "recomputed": {"table": table, "n_pairs": len(keys), "diff": diff, "tasks": len(per_task)},
        "stored_diff": stored["estimate"]["diff"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument(
        "--negative-control",
        action="store_true",
        help="Check that an in-memory change to one paired outcome is detected",
    )
    args = parser.parse_args()

    def load(name: str) -> dict:
        return json.loads((args.raw / name).read_text(encoding="utf-8"))

    stored = load("comparison.stored.json")
    base = load("results.base.json")["analysis_rows"]
    candidate = load("results.candidate.json")["analysis_rows"]
    result = reproduce(stored, base, candidate)
    passed = all(result["checks"].values())
    if args.negative_control and passed:
        modified = deepcopy(candidate)
        paired = by_key(base)
        row = next(
            row
            for row in modified
            if row["status"] == "completed" and (row["task_hash"], row["seed"]) in paired
        )
        row["resolved"] = not row["resolved"]
        checks = reproduce(stored, base, modified)["checks"]
        detected = (
            not checks["library_recompute_equals_stored_analysis"]
            and not checks["paired_table_equal"]
        )
        result["negative_control"] = {
            "detected": detected,
            "task_hash": row["task_hash"],
            "seed": row["seed"],
            "failed_checks": [name for name, ok in checks.items() if not ok],
        }
        passed = detected
    print(json.dumps(result, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
