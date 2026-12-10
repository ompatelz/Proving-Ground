"""Recompute the stored comparison from the exported analysis_rows only (no API, no database).

Usage: uv run python reproduce_comparison.py --raw ../raw
Check A reproduces the stored analysis with the original parameters.
Check B recomputes the paired table, rates, difference and flips.
Exit 0 only if every check passes.
"""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from proving_ground import analysis

ap = argparse.ArgumentParser()
ap.add_argument("--raw", type=Path, required=True)
a = ap.parse_args()


def load(name: str) -> dict:
    return json.loads((a.raw / name).read_text(encoding="utf-8"))


stored, base, cand = (
    load("comparison.stored.json"),
    load("results.base.json"),
    load("results.candidate.json"),
)
a_ = stored["analysis"]
bootstrap = a_["bootstrap"]
checks: dict[str, bool] = {}

# A: library recomputation at the stored parameters
params = {
    "confidence": stored["estimate"]["level"],
    "bootstrap_resamples": bootstrap["resamples"],
    "bootstrap_seed": bootstrap["seed"],
}
re = analysis.compare(base["analysis_rows"], cand["analysis_rows"], **params)
checks["library_recompute_equals_stored_analysis"] = json.dumps(re, sort_keys=True) == json.dumps(
    a_, sort_keys=True
)
checks["matched_set_hash_equal"] = re["matched_set_hash"] == stored["matched_set_hash"]


# B: independent stdlib computation (agent-side trials only; no infra exclusions in this run)
def by_key(rows):
    return {
        (r["task_hash"], r["seed"]): r["resolved"]
        for r in rows
        if r["status"] in analysis.rows.AGENT_STATUSES
    }


b, c = by_key(base["analysis_rows"]), by_key(cand["analysis_rows"])
keys = sorted(set(b) & set(c))
tab = {"both": 0, "only_base": 0, "only_candidate": 0, "neither": 0}
for k in keys:
    tab[
        "both"
        if b[k] and c[k]
        else "only_base"
        if b[k]
        else "only_candidate"
        if c[k]
        else "neither"
    ] += 1
checks["paired_table_equal"] = tab == {
    "both": stored["table"]["both"],
    "only_base": stored["table"]["only_base"],
    "only_candidate": stored["table"]["only_candidate"],
    "neither": stored["table"]["neither"],
}
checks["n_pairs_equal"] = len(keys) == stored["n_pairs"]
per_task = defaultdict(lambda: [0, 0, 0])  # n, base wins, cand wins
for t, s in keys:
    per_task[t][0] += 1
    per_task[t][1] += b[(t, s)]
    per_task[t][2] += c[(t, s)]
diff = sum(v[2] / v[0] - v[1] / v[0] for v in per_task.values()) / len(per_task)
checks["task_mean_difference_equal"] = abs(diff - stored["estimate"]["diff"]) < 1e-12
flips = {t for t, v in per_task.items() if v[1] != v[2]}
checks["flipped_task_count_equal"] = len(flips) == len(stored["flips"])
print(
    json.dumps(
        {
            "checks": checks,
            "recomputed": {
                "table": tab,
                "n_pairs": len(keys),
                "diff": diff,
                "tasks": len(per_task),
            },
            "stored_diff": stored["estimate"]["diff"],
        },
        indent=2,
    )
)
sys.exit(0 if all(checks.values()) else 1)
