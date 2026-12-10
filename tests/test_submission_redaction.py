"""Retained submission evidence never holds the attempt's proxy credential (F13).

A fake agent echoes its own short-lived PG_PROXY_TOKEN into full replacements, a diff, a rejected
diff path, a trace kind and summary that straddle the truncation limits, and private nested
reasoning fields. The worker must still score the original content; only the stored artifacts, the
trial detail and the error text are redacted, and provenance says which hash is which."""

import hashlib
import json

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import make_run, run_server
from test_api import R, W
from test_worker import drain

from proving_ground import budget
from proving_ground import synthetic_suite as syn
from proving_ground.api import create_app

pytestmark = requires_platform

TASK = "syn-add"
PATH, GOLD = next(
    (p, c) for tid, reps in syn.gold_patches().items() if tid == TASK for p, c in reps
)
NEW = GOLD.rstrip("\n") + "\n# {token}\n"
SCRIPT = f"""
import difflib, json, os, sys
mode = sys.argv[1]
task = json.loads(sys.stdin.read())["task"]
path, old = task["writable_paths"][0], task["files"][task["writable_paths"][0]]
tok, marker = os.environ["PG_PROXY_TOKEN"], os.environ["PG_AGENT_MARKER"]
new = {NEW!r}.format(token=tok)
trace = [{{"kind": "k" * 20 + tok, "summary": "x" * 1985 + tok, "reasoning": "PRIVATE-CHAIN",
          "thought": {{"nested": "PRIVATE-THOUGHT"}}, "tokens": 3}}]
if mode == "replacements":
    out = {{"replacements": [[path, new]], "trace": trace}}
elif mode == "diff":
    diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        "a/" + path, "b/" + path))
    out = {{"patch": {{"format": "pg-unified-diff/1", "diff": diff}}, "trace": trace}}
else:
    nl = chr(10)
    bad = nl.join(["--- a/" + tok + ".py", "+++ b/" + tok + ".py", "@@ -1 +1 @@", "-a", "+b", ""])
    out = {{"patch": {{"format": "pg-unified-diff/1", "diff": bad}}, "trace": trace}}
print(marker + json.dumps(out))
"""


@pytest.fixture
def tokens(monkeypatch):
    seen: list[str] = []
    real = budget.issue_credential

    def spy(*a, **k):
        seen.append(real(*a, **k))
        return seen[-1]

    monkeypatch.setattr(budget, "issue_credential", spy)
    return seen


def _all_text(pool, api, run_id):
    """Everything retained or served for the run's trial, as text."""
    with pool.connection() as c:
        t = c.execute("SELECT trial_id FROM trials WHERE run_id=%s", (run_id,)).fetchone()
        rows = c.execute(
            "SELECT kind, content, sha256 FROM artifacts WHERE trial_id=%s", (t["trial_id"],)
        ).fetchall()
        res = c.execute("SELECT * FROM results WHERE trial_id=%s", (t["trial_id"],)).fetchone()
    http = api.get(f"/v1/trials/{t['trial_id']}")
    assert http.status_code == 200, http.text
    served = {"trial": http.text}
    for row in rows:
        r = api.get(f"/v1/trials/{t['trial_id']}/artifacts/{row['kind']}")
        if r.status_code == 200:
            served[f"http:{row['kind']}"] = r.text
    stored = {r["kind"]: bytes(r["content"]).decode("utf-8", "replace") for r in rows}
    return stored, served, res, {r["kind"]: r["sha256"] for r in rows}


def _scenario(pool, api, tokens, mode):
    with pool.connection() as c:
        make_run(
            c, request_id=f"redact-{mode}", adapter="anvil", task_ids=[TASK],
            config={"command": ["python", "-c", SCRIPT, mode]},
        )  # fmt: skip
    drain(pool)
    with pool.connection() as c:
        run_id = c.execute(
            "SELECT run_id FROM runs WHERE request_id=%s", (f"redact-{mode}",)
        ).fetchone()["run_id"]
    assert len(tokens) >= 1
    return tokens[-1], *_all_text(pool, api, run_id)


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {R}"}, timeout=30)


def _assert_clean(token, stored, served, res):
    blobs = [*stored.values(), *served.values(), json.dumps(res, default=str)]
    for blob in blobs:
        assert token not in blob
        assert token[:9] not in blob  # no prefix either ("pgt_" + 5 characters)
    trace = stored["trace"]
    assert "PRIVATE-CHAIN" not in trace and "PRIVATE-THOUGHT" not in trace
    event = json.loads(trace)[0]
    assert set(event) == {"kind", "summary", "tokens"} and event["tokens"] == 3
    assert len(event["kind"]) <= 32 and len(event["summary"]) <= 2000


@pytest.mark.parametrize("mode", ["replacements", "diff"])
def test_credential_in_a_valid_submission_is_scored_but_never_retained(pool, api, tokens, mode):
    token, stored, served, res, sha = _scenario(pool, api, tokens, mode)
    # scoring used the original content (comment containing the token): still resolved
    assert res["status"] == "completed" and res["resolved"] is True, res["detail"]
    _assert_clean(token, stored, served, res)
    assert "[REDACTED]" in stored["patch"]
    if mode == "diff":
        assert "[REDACTED]" in stored["submission_diff"]
    ev = res["provenance"]["submission_evidence"]
    original = NEW.format(token=token)
    execution = json.dumps([[PATH, original]], sort_keys=True) if mode == "replacements" else None
    assert ev["redacted"] is True and ev["artifact_content"] == "redacted_evidence"
    assert ev["format"] == ("replacements" if mode == "replacements" else "unified_diff")
    if execution is not None:
        assert ev["execution_sha256"] == hashlib.sha256(execution.encode()).hexdigest()
    # the artifact hash describes the redacted evidence, not the executed content
    assert sha["patch"] != ev["execution_sha256"]
    assert hashlib.sha256(stored["patch"].encode()).hexdigest() == sha["patch"]


def test_credential_in_a_rejected_diff_path_is_not_retained_in_error_or_artifact(pool, api, tokens):
    token, stored, served, res, _ = _scenario(pool, api, tokens, "rejected")
    assert res["status"] == "agent_error" and "invalid submission" in res["detail"]
    assert "[REDACTED]" in res["detail"] and "[REDACTED]" in stored["submission_diff"]
    _assert_clean(token, stored, served, res)
    assert res["provenance"]["submission_evidence"]["redacted"] is True
