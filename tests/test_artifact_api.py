"""End-to-end HTTP behaviour of artifact quotas and pruning against real PostgreSQL: a payload that
is gone must read as 410 + metadata (never 500) on every reader, and loss must be visible."""

import hashlib
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server
from test_artifact_lifecycle import WRITER, _finish, _run

from proving_ground import artifact_lifecycle as al
from proving_ground.api import create_app

pytestmark = requires_platform
W, R = "write-token-123", "read-token-123"


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=30)


def _reader(api):
    return httpx.Client(base_url=api.base_url, headers={"Authorization": f"Bearer {R}"}, timeout=30)


def _quota(pool, a=1000, t=8000, r=100_000, tot=1_000_000):
    with pool.connection() as c:
        al.set_quota_policy(c, WRITER, al.QuotaPolicy(a, t, r, tot))


def test_gone_payloads_are_410_with_metadata_and_views_show_absent(pool, api):
    _quota(pool)
    _run(pool, 1)
    big = b"B" * 1001
    claim = _finish(pool, {"agent_log": big, "patch": big, "trace": b"[]", "score": b"{}"})
    tid = claim["trial_id"]
    log = api.get(f"/v1/trials/{tid}/artifacts/agent_log")
    assert log.status_code == 410 and log.headers["content-type"].startswith("application/json")
    assert log.json() == {
        "detail": "artifact payload is not available",
        "kind": "agent_log",
        "attempt_no": 1,
        "state": "quota_dropped",
        "reason": "quota:artifact_bytes",
        "sha256": hashlib.sha256(big).hexdigest(),
        "size": 1001,
        "essential": False,
    }
    patch = api.get(f"/v1/trials/{tid}/artifacts/patch")
    assert patch.status_code == 410 and patch.json()["essential"] is True
    ok = api.get(f"/v1/trials/{tid}/artifacts/trace")
    assert ok.status_code == 200 and ok.content == b"[]"
    assert ok.headers["x-content-sha256"] == hashlib.sha256(b"[]").hexdigest()
    assert api.get(f"/v1/trials/{tid}/artifacts/nothing").status_code == 404
    assert api.get(f"/v1/trials/{tid}/artifacts/BAD..").status_code == 404
    detail = api.get(f"/v1/trials/{tid}")  # NULL payloads must not break the trial view
    assert detail.status_code == 200
    body = detail.json()
    assert body["patch"] == {"files": [], "diff": ""}
    avail = {a["kind"]: (a["state"], a["available"]) for a in body["artifacts"]}
    assert avail == {
        "agent_log": ("quota_dropped", False),
        "patch": ("quota_dropped", False),
        "trace": ("stored", True),
        "score": ("stored", True),
    }
    assert api.get(f"/v1/runs/{claim['run_id']}/results").status_code == 200
    ev = api.get(f"/v1/runs/{claim['run_id']}/events", params={"follow": "false"}).text
    dropped = [json.loads(line[6:]) for line in ev.splitlines() if line.startswith("data: ") and "artifact_quota_dropped" in line]  # fmt: skip
    assert {(d["payload"]["kind"], d["payload"]["essential"]) for d in dropped} == {
        ("agent_log", False),
        ("patch", True),
    }


def test_dropped_trace_does_not_break_trial_detail(pool, api):
    _quota(pool)
    _run(pool, 1)
    claim = _finish(pool, {"trace": b"t" * 1001, "patch": b"{}"})
    r = api.get(f"/v1/trials/{claim['trial_id']}")
    assert r.status_code == 200 and r.json()["trajectory"] == []


def test_pruned_payload_is_410_and_trial_detail_survives(pool, api):
    _run(pool, 1)
    claim = _finish(
        pool, {"agent_log": b"PAYLOAD-XYZ", "trace": b"[]", "patch": b"{}", "score": b"{}"}
    )
    time.sleep(0.05)
    cutoff = datetime.now(UTC) + timedelta(seconds=0)
    body = {"cutoff": cutoff.isoformat(), "kinds": ["agent_log", "trace"], "limit": 10}
    prev = _reader(api).post("/v1/artifacts/prune/preview", json=body)
    assert prev.status_code == 200 and len(prev.json()["candidates"]) == 2
    assert "PAYLOAD-XYZ" not in json.dumps(prev.json()["candidates"])  # metadata only
    assert _reader(api).post("/v1/artifacts/prune", json=body | {"reason": "r"}).status_code == 403
    assert api.post("/v1/artifacts/prune", json=body | {"reason": "r", "digest": "0" * 64}).status_code == 409  # fmt: skip
    assert api.post("/v1/artifacts/prune", json=body | {"digest": prev.json()["digest"]}).status_code == 422  # reason required  # fmt: skip
    done = api.post("/v1/artifacts/prune", json=body | {"reason": "retention", "digest": prev.json()["digest"]})  # fmt: skip
    assert done.status_code == 200 and done.json()["artifacts_pruned"] == 2
    gone = api.get(f"/v1/trials/{claim['trial_id']}/artifacts/agent_log")
    assert gone.status_code == 410 and gone.json()["state"] == "pruned"
    assert gone.json()["reason"] == "retention"
    detail = api.get(f"/v1/trials/{claim['trial_id']}")
    assert detail.status_code == 200 and detail.json()["trajectory"] == []
    assert api.get(f"/v1/trials/{claim['trial_id']}/artifacts/patch").status_code == 200


def test_lifecycle_endpoints_validate_and_authorize(pool, api):
    ro, anon = _reader(api), httpx.Client(base_url=api.base_url, timeout=30)
    assert anon.get("/v1/artifacts/usage").status_code == 401
    assert ro.get("/v1/artifacts/usage").status_code == 200
    quota = {"max_artifact_bytes": 10, "max_trial_bytes": 20, "max_run_bytes": 30, "max_total_bytes": 40}  # fmt: skip
    assert ro.put("/v1/artifacts/quota", json=quota).status_code == 403
    assert (
        api.put("/v1/artifacts/quota", json=quota | {"max_artifact_bytes": 99}).status_code == 422
    )
    assert api.put("/v1/artifacts/quota", json=quota | {"max_run_bytes": 1.5}).status_code == 422
    assert api.put("/v1/artifacts/quota", json={"max_artifact_bytes": 1}).status_code == 422
    assert api.put("/v1/artifacts/quota", json=quota).status_code == 200
    seen = ro.get("/v1/artifacts/usage").json()
    assert seen["quota"]["max_total_bytes"] == 40 and seen["usage"]["total"]["bytes"] == 0
    now = datetime.now(UTC)
    for bad in (
        {"cutoff": "not a date"},
        {"cutoff": now.replace(tzinfo=None).isoformat()},  # naive
        {"cutoff": (now + timedelta(days=1)).isoformat()},  # future
        {"cutoff": now.isoformat(), "kinds": ["patch"]},  # essential without opt-in
        {"cutoff": now.isoformat(), "kinds": "agent_log"},
        {"cutoff": now.isoformat(), "limit": True},
        {"cutoff": now.isoformat(), "bogus": 1},
        {},
    ):
        assert ro.post("/v1/artifacts/prune/preview", json=bad).status_code == 422, bad


def _snapshot(pool):
    with pool.connection() as c:
        return (
            c.execute("SELECT count(*) n FROM artifacts WHERE state='stored'").fetchone()["n"],
            c.execute("SELECT count(*) n FROM artifact_prunes").fetchone()["n"],
            c.execute("SELECT count(*) n FROM artifact_tombstones").fetchone()["n"],
            al.usage(c)["total"],
        )


def test_prune_requires_a_valid_preview_digest_and_changes_nothing_otherwise(pool, api):
    _run(pool, 1)
    _finish(pool, {"agent_log": b"L", "trace": b"[]", "patch": b"{}"})
    time.sleep(0.05)
    body = {"cutoff": datetime.now(UTC).isoformat(), "kinds": ["agent_log", "trace"], "reason": "r"}
    good = api.post("/v1/artifacts/prune/preview", json=body).json()["digest"]
    before = _snapshot(pool)
    absent = {k: v for k, v in body.items() if k != "digest"}
    for bad in (
        absent,
        body | {"digest": None},
        body | {"digest": 12},
        body | {"digest": ["x"]},
        body | {"digest": ""},
        body | {"digest": good[:63]},
        body | {"digest": good + "0"},
        body | {"digest": good.upper()},
        body | {"digest": "g" * 64},
    ):
        r = api.post("/v1/artifacts/prune", json=bad)
        assert r.status_code == 422, (bad.get("digest", "<absent>"), r.text)
    assert api.post("/v1/artifacts/prune", json=body | {"digest": "0" * 64}).status_code == 409
    assert _snapshot(pool) == before  # no payload, audit row, tombstone or counter changed
    ok = api.post("/v1/artifacts/prune", json=body | {"digest": good})
    assert ok.status_code == 200 and ok.json()["artifacts_pruned"] == 2
    stale = api.post("/v1/artifacts/prune", json=body | {"digest": good})  # eligible set changed
    assert stale.status_code == 409
    assert _snapshot(pool)[1] == 1
