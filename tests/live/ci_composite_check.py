# ruff: noqa: E402
"""Checks what the real `uses: ./action` composite produced (outputs, verdict file, summary).

Inputs come from the environment so the workflow can pass step outputs verbatim. Synthetic data only;
writes sanitized evidence (ids, verdict, key) and asserts no token value appears in anything retained.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
_s = importlib.util.spec_from_file_location("pg_action", ROOT / "action" / "pg_action.py")
pg = importlib.util.module_from_spec(_s)
_s.loader.exec_module(pg)


def check(env: dict[str, str], http: httpx.Client, evidence: dict) -> dict:
    spec = json.loads(Path(env["SPEC"]).read_text("utf-8"))
    assert env["OUT_VERDICT"] == "inconclusive", env["OUT_VERDICT"]
    assert env["OUT_KEY"] == pg.cache_identity(spec, "base"), (
        "base-cache-key is the base content identity"
    )
    verdict_path = Path(env["OUT_VERDICT_FILE"])
    v = json.loads(verdict_path.read_text("utf-8"))
    assert v["verdict"] == "inconclusive" and v["n_pairs"] == 8
    assert v["base_run_id"] == evidence["base_run_id"], "composite reused the finished base run"
    assert v["candidate_run_id"] not in evidence["candidate_run_ids"], (
        "composite started a fresh candidate"
    )
    comp = http.get(f"/v1/comparisons/{v['comparison_id']}").json()
    assert comp["gate"]["verdict"] == "inconclusive" and comp["n_pairs"] == 8
    # The composite refuses to render synthetic fixture data as a result (no allow-synthetic input):
    # it must fail after evaluating, write no summary, and mark the verdict synthetic.
    assert v.get("synthetic") is True, "verdict must be flagged synthetic"
    assert env["GATE_OUTCOME"] == "failure", env["GATE_OUTCOME"]
    assert not Path(env["SUMMARY"]).exists(), "no summary may be rendered for synthetic data"
    summary = ""
    out = {
        "note": "synthetic composite-action integration; not a benchmark or agent-quality result",
        "verdict": v["verdict"],
        "base_run_id": v["base_run_id"],
        "candidate_run_id": v["candidate_run_id"],
        "comparison_id": v["comparison_id"],
        "base_cache_key": env["OUT_KEY"],
        "composite_step": "failed by design: refuses to render synthetic data",
    }
    text = json.dumps(out, indent=2)
    for secret in (env["PG_API_TOKEN"], env["PG_READ_TOKEN"]):
        assert secret not in text + json.dumps(v) + summary, "authorization value leaked"
    return out


if __name__ == "__main__":
    keys = (
        "SPEC",
        "OUT_VERDICT",
        "OUT_KEY",
        "OUT_VERDICT_FILE",
        "SUMMARY",
        "GATE_OUTCOME",
        "PG_API_TOKEN",
        "PG_READ_TOKEN",
    )
    env = {k: os.environ[k] for k in keys}
    api = os.environ["PG_LIVE_API"]
    http = httpx.Client(
        base_url=api, headers={"Authorization": f"Bearer {env['PG_READ_TOKEN']}"}, timeout=30
    )
    evidence = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    result = check(env, http, evidence)
    Path(sys.argv[2]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
