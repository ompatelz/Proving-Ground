# ruff: noqa: E402
"""CI smoke: two real action invocations against a RUNNING local stack (synthetic data only).

Reuses seed_live (suite import, policy, mock fixture agents, action `evaluate`). Asserts the first
invocation's finished base run is reused by the second, the candidate run is fresh, the comparison is
stored, and the tiny synthetic design gives the expected `inconclusive` verdict. Writes sanitized
evidence only (ids, verdict, counts); proves synthetic action integration, not agent capability.

PG_LIVE_API=http://127.0.0.1:8123 PG_API_TOKEN=... PG_READ_TOKEN=... python tests/live/ci_action_smoke.py OUT.json
"""

import json
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import seed_live

API = os.environ["PG_LIVE_API"]
WRITE, READ = os.environ["PG_API_TOKEN"], os.environ["PG_READ_TOKEN"]
TIMEOUT_S = 300


def main(out: Path) -> None:
    first = seed_live.seed(API, WRITE, "ci-smoke")  # invocation 1: base + candidate + comparison
    second = seed_live.pg.evaluate(  # invocation 2: a separate evaluation of the same spec
        seed_live.pg.Client(API, WRITE, allow_local=True),
        first["spec"],
        "live-noninferiority",
        poll_s=1,
        timeout_s=TIMEOUT_S,
    )
    v1, v2 = first["verdict"], second
    assert v1["base_run_id"] == v2["base_run_id"], "finished base run must be reused"
    assert v1["candidate_run_id"] != v2["candidate_run_id"], (
        "second invocation needs a fresh candidate"
    )
    assert v1["comparison_id"] != v2["comparison_id"]

    http = httpx.Client(base_url=API, headers={"Authorization": f"Bearer {READ}"}, timeout=30)
    all_runs = http.get("/v1/runs").json()["runs"]
    controls = [r for r in all_runs if r["agent"]["name"].startswith("pg-control-")]
    assert len(controls) == 2, "seed ran the trusted gold and empty controls"
    runs = [r for r in all_runs if r not in controls]
    assert len(runs) == 3, f"expected 1 base + 2 candidates, got {len(runs)}"
    assert {r["status"] for r in runs} == {"completed"}
    for v in (v1, v2):
        comp = http.get(f"/v1/comparisons/{v['comparison_id']}").json()
        assert comp["controls"]["verified"] is True, comp["controls"]
        assert comp["n_pairs"] == 8 and comp["gate"]["verdict"] == v["verdict"] == "inconclusive"
        assert any(r.startswith("design_unsupported") for r in comp["gate"]["reasons"])
    evidence = {
        "note": "synthetic harness integration smoke; not a benchmark or agent-quality result",
        "base_run_id": v1["base_run_id"],
        "candidate_run_ids": [v1["candidate_run_id"], v2["candidate_run_id"]],
        "comparison_ids": [v1["comparison_id"], v2["comparison_id"]],
        "verdicts": [v1["verdict"], v2["verdict"]],
        "n_pairs": 8,
        "run_count": len(runs),
    }
    if spec_out := os.environ.get(
        "PG_SMOKE_SPEC_OUT"
    ):  # lets a later step drive the composite action
        Path(spec_out).write_text(json.dumps(first["spec"]), encoding="utf-8")
    text = json.dumps(evidence, indent=2)
    for secret in (WRITE, READ):
        assert secret not in text, "authorization value leaked into evidence"
    out.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
