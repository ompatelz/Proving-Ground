"""Drive one synthetic evaluation through the real API (worker + scorer run out of process).

Usage: PG_API_TOKEN=<write token> python run_evaluation.py --api http://127.0.0.1:28000 --out raw
Writes the stored comparison and both result exports for the synthetic suite.
"""

import argparse
import json
import os
import time
from pathlib import Path

import httpx

from proving_ground import synthetic_suite as syn

ap = argparse.ArgumentParser()
ap.add_argument("--api", required=True)
ap.add_argument("--out", type=Path, required=True)
ap.add_argument("--seeds", default="0,1,2")
ap.add_argument("--timeout", type=float, default=600)
a = ap.parse_args()
seeds = [int(s) for s in a.seeds.split(",")]
a.out.mkdir(parents=True, exist_ok=True)
tag = "evid1"
http = httpx.Client(
    base_url=a.api, headers={"Authorization": f"Bearer {os.environ['PG_API_TOKEN']}"}, timeout=30
)


def post(path: str, body: dict) -> dict:
    r = http.post(path, json=body)
    r.raise_for_status()
    return r.json()


post("/v1/suites/import", syn.import_body(controls_policy="required"))
syn.run_trusted_controls(http, timeout_s=a.timeout)  # server-run gold/empty controls
common = {"image": "python:3.12-slim", "model": syn.MODEL, "source_revision": "synthetic"}
base_agent = post(
    "/v1/agents",
    {
        "name": "naive-baseline",
        "version": "1",
        "adapter": "naive",
        **common,
        "config": {"model": syn.MODEL},
    },
)
cand_agent = post(
    "/v1/agents",
    {
        "name": "mock-gold",
        "version": "1",
        "adapter": "mock",
        **common,
        "config": {"patches": syn.gold_patches(), "llm_calls": 1},
    },
)


def start(name: str, agent: dict) -> dict:
    return post(
        "/v1/runs",
        {
            "client_request_id": f"{tag}-{name}",
            "agent": {"agent_id": agent["agent_id"]},
            "suite": {"suite_id": "synthetic", "version": "synthetic-v1"},
            "seeds": seeds,
            "concurrency": 4,
            "scorer_version": "docker-unittest-runner",
            "analysis_version": "none",
            "budgets": {
                "agent_timeout_s": 60,
                "per_trial_tokens": 5000,
                "per_trial_usd": 0.05,
                "per_run_usd": 1,
            },
        },
    )


base, cand = start("base", base_agent), start("candidate", cand_agent)
deadline = time.monotonic() + a.timeout
while True:
    st = [http.get(f"/v1/runs/{r['run_id']}").json()["status"] for r in (base, cand)]
    if all(s in ("completed", "failed", "cancelled") for s in st):
        break
    if time.monotonic() > deadline:
        raise SystemExit("timeout: is a worker running?")
    time.sleep(1)
print("run statuses", st)
cmp_ = post(
    "/v1/comparisons",
    {
        "client_request_id": f"{tag}-cmp",
        "base_run_id": base["run_id"],
        "candidate_run_id": cand["run_id"],
        "confidence": 0.9,
        "bootstrap_resamples": 2000,
        "bootstrap_seed": 0,
    },
)


def export(name: str, endpoint: str) -> None:
    response = http.get(endpoint)
    response.raise_for_status()
    (a.out / name).write_text(
        json.dumps(response.json(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


export("comparison.stored.json", f"/v1/comparisons/{cmp_['comparison_id']}")
export("results.base.json", f"/v1/runs/{base['run_id']}/results")
export("results.candidate.json", f"/v1/runs/{cand['run_id']}/results")
print("comparison", cmp_["comparison_id"])
