# ruff: noqa: E501, E402
"""Seed a RUNNING Proving Ground API with synthetic harness runs through the real action flow.

Not a benchmark: the suite is the platform's synthetic harness suite and the agents are mock
adapters replaying gold patches. Usage: PG_API_TOKEN=... python tests/live/seed_live.py http://127.0.0.1:8110
"""

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
_s = importlib.util.spec_from_file_location("pg_action", ROOT / "action" / "pg_action.py")
pg = importlib.util.module_from_spec(_s)
_s.loader.exec_module(pg)

from proving_ground import synthetic_suite as syn  # noqa: E402

DIGEST = os.environ.get(
    "PG_SEED_IMAGE",
    "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
)


def seed(api: str, token: str, tag: str) -> dict:
    http = httpx.Client(base_url=api, headers={"Authorization": f"Bearer {token}"}, timeout=30)

    def post(path, body):
        r = http.post(path, json=body)
        r.raise_for_status()
        return r.json()

    post("/v1/suites/import", syn.import_body(controls_policy="required"))
    syn.run_trusted_controls(http)
    suite = http.get("/v1/suites/synthetic", params={"version": "synthetic-v1"}).json()
    post(
        "/v1/policies",
        {
            "name": "live-noninferiority",
            "quality_mode": "noninferiority",
            "quality_margin": 0.1,
            "confidence": 0.9,
            "min_pairs": 4,
            "max_excluded_fraction": 0.5,
            "schema": "pg-gate-policy/1",
        },
    )
    gold = syn.gold_patches()
    partial = {k: v for k, v in gold.items() if k != "syn-clamp"}

    def agent(name, patches, rev):
        return {
            "name": name,
            "version": tag,
            "adapter": "mock",
            "model": syn.MODEL,
            "git_sha": rev * 40,
            "image_digest": DIGEST,
            "config": {"patches": patches, "llm_calls": 0},
        }

    spec = {
        "suite": {"suite_id": "synthetic", "version": "synthetic-v1", "hash": suite["suite_hash"]},
        "task_hashes": [t["task_hash"] for t in suite["tasks"]],
        "seeds": [0, 1],
        "budgets": {
            "per_trial_usd": 0.1,
            "per_run_usd": 1.0,
            "agent_timeout_s": 120,
            "score_timeout_s": 60,
            "per_trial_tokens": 20000,
        },
        "scorer_version": "docker-unittest-runner",
        "analysis_version": "pg-analysis/1",
        "image_digests": [DIGEST],
        "agents": {
            "base": agent("live-base", gold, "1"),
            "candidate": agent("live-cand", partial, "2"),
        },
    }
    client = pg.Client(api, token, allow_local=True)
    verdict = pg.evaluate(client, spec, "live-noninferiority", poll_s=1, timeout_s=300)
    return {"spec": spec, "verdict": verdict}


if __name__ == "__main__":
    out = seed(
        sys.argv[1],
        os.environ["PG_API_TOKEN"],
        sys.argv[2] if len(sys.argv) > 2 else str(int(time.time())),
    )
    print(json.dumps(out["verdict"], indent=1)[:3000])
