# ruff: noqa: E501, E402
"""Seed a RUNNING API with hostile-looking text (HTML, a fake secret) to check the dashboard escapes
and masks it. All strings are inert test data. Usage: PG_API_TOKEN=... python tests/live/xss_probe.py API_URL"""

import copy
import os
import sys
import time

import httpx

from proving_ground import synthetic_suite as syn

HOSTILE = '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>'
SECRET = "sk-probeprobeprobeprobe1234567890"


def main(api: str, token: str) -> dict:
    http = httpx.Client(base_url=api, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    body = syn.import_body("probe-suite", "probe-v1")  # tasks are re-versioned by import_body
    body["source"]["name"] = HOSTILE
    body["source"]["terms_review"] = f"reviewed {SECRET}"
    for t in body["tasks"]:
        t["task"]["suite_version"] = "probe-v1"
    http.post("/v1/suites/import", json=body).raise_for_status()
    gold = copy.deepcopy(syn.gold_patches())
    patches = {k: [["solution.py", f"# {HOSTILE} {SECRET}\n" + v[0][1]]] for k, v in gold.items()}
    tag = str(int(time.time()))
    agent = {
        "name": "probe",
        "version": tag,
        "adapter": "mock",
        "model": syn.MODEL,
        "image": "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
        "source_revision": "p" * 40,
        "config": {"patches": patches, "llm_calls": 0},
    }
    a = http.post("/v1/agents", json=agent)
    a.raise_for_status()
    run = http.post(
        "/v1/runs",
        json={
            "client_request_id": f"probe-{tag}",
            "agent": {"agent_id": a.json()["agent_id"]},
            "suite": {"suite_id": "probe-suite", "version": "probe-v1"},
            "seeds": [0],
            "scorer_version": "docker-unittest-runner",
            "analysis_version": "pg-analysis/1",
            "limits": {"memory_mb": 512},
            "concurrency": 1,
            "budgets": {
                "per_trial_usd": 0.1,
                "per_run_usd": 1.0,
                "agent_timeout_s": 120,
                "score_timeout_s": 60,
                "per_trial_tokens": 20000,
            },
        },
    )
    run.raise_for_status()
    return run.json()


if __name__ == "__main__":
    print(main(sys.argv[1], os.environ["PG_API_TOKEN"])["run_id"])
