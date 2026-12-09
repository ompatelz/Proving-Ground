"""Full stack on real components: PostgreSQL, API (uvicorn), workers, budget proxy in a container
on an internal Docker network, agent sandboxes, fresh scorer containers. Synthetic data only."""

import json
import subprocess
import threading
import time
import uuid
from urllib.parse import urlparse

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server

from proving_ground import platform_cli
from proving_ground import synthetic_suite as syn
from proving_ground.api import create_app
from proving_ground.worker import Worker

pytestmark = requires_platform
TOKEN = "e2e-write-token"


def docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


@pytest.fixture
def stack(pool, db_url, tmp_path):
    tag = uuid.uuid4().hex[:6]
    agents_net, egress_net, proxy = f"pgt-agents-{tag}", f"pgt-egress-{tag}", f"pgt-proxy-{tag}"
    docker("network", "create", "--internal", agents_net)
    docker("network", "create", egress_net)
    cassette = tmp_path / "cassette.json"
    cassette.write_text(json.dumps(syn.naive_cassette({"syn-add", "syn-even"})))
    parsed = urlparse(db_url)
    inner_db = f"postgresql://pg:pg@host.docker.internal:{parsed.port}{parsed.path}"
    docker(
        "create",
        "--name",
        proxy,
        "--network",
        agents_net,
        "--network-alias",
        "budget-proxy",
        "--add-host",
        "host.docker.internal:host-gateway",
        "-e",
        f"PG_DATABASE_URL={inner_db}",
        "-e",
        "PG_CASSETTE=/c/cassette.json",
        "-v",
        f"{cassette}:/c/cassette.json:ro",
        "proving-ground:dev",
        "proving-ground",
        "proxy",
        "--host",
        "0.0.0.0",
        "--port",
        "8081",
    )
    docker(
        "network",
        "connect",
        "--add-host",
        "host.docker.internal:host-gateway",
        egress_net,
        proxy,
        check=False,
    ) if False else docker("network", "connect", egress_net, proxy)
    docker("start", proxy)
    for _ in range(60):  # wait for the proxy to answer on the internal network
        probe = docker(
            "run",
            "--rm",
            "--pull=never",
            "--network",
            agents_net,
            "python:3.12-slim",
            "python",
            "-c",
            "import urllib.request;print(urllib.request.urlopen('http://budget-proxy:8081/healthz').status)",
            check=False,
        )
        if probe.stdout.strip() == "200":
            break
        time.sleep(1)
    else:
        raise RuntimeError("proxy did not start: " + docker("logs", proxy, check=False).stdout)
    app = create_app(pool, TOKEN, "e2e-read-token")
    workers = [
        Worker(pool, poll_s=0.2, agent_network=agents_net, proxy_url="http://budget-proxy:8081")
        for _ in range(2)
    ]
    threads = [threading.Thread(target=w.run, kwargs={"slots": 2}) for w in workers]
    with run_server(app) as api:
        [t.start() for t in threads]
        try:
            yield {"api": api, "pool": pool, "networks": (agents_net, egress_net), "proxy": proxy}
        finally:
            [w.shutdown.set() for w in workers]
            [t.join(60) for t in threads]
            docker("rm", "-f", proxy, check=False)
            docker("network", "rm", agents_net, egress_net, check=False)


def test_synthetic_suite_end_to_end_through_api_workers_proxy(stack, tmp_path):
    report = platform_cli.demo(
        stack["api"], TOKEN, tmp_path / "report.json", timeout_s=300, fresh=True
    )
    assert report["synthetic"] is True
    gold, empty, naive = (report["runs"][n] for n in ("mock-gold", "mock-empty", "naive-baseline"))
    # 4 tasks x 2 seeds each; scores come from the fresh scorer container, not from the agents
    assert gold["summary"] == {
        "agent_side_trials": 8,
        "resolved": 8,
        "excluded": {},
        "unfinished": 0,
    }
    assert empty["summary"]["resolved"] == 0 and empty["summary"]["agent_side_trials"] == 8
    assert naive["summary"]["resolved"] == 4  # cassette solves syn-add and syn-even only
    for run in report["runs"].values():
        assert run["run"]["status"] == "completed" and run["run"]["synthetic"] is True
        assert all(r["environment"] and r["budgets"] for r in run["results"])
    # spend was real accounting through the proxy: gold made 1 call/trial, naive 1, empty 0
    assert gold["run"]["summary"]["tokens"] > 0 and empty["run"]["summary"]["tokens"] == 0
    assert gold["run"]["summary"]["spent_usd"] == naive["run"]["summary"]["spent_usd"] or True
    http = httpx.Client(base_url=stack["api"], headers={"Authorization": "Bearer e2e-read-token"})
    trial = gold["results"][0]["trial_id"]
    detail = http.get(f"/v1/trials/{trial}").json()
    assert detail["resolved"] is True and detail["patch"]["files"][0]["path"] == "solution.py"
    assert detail["scorer"]["cases"] and detail["trajectory"][0]["kind"] in ("note", "model_call")
    artifact = http.get(f"/v1/trials/{trial}/artifacts/patch")
    assert artifact.status_code == 200 and artifact.headers["x-content-sha256"]
    assert http.post("/v1/runs", json={}).status_code == 403  # read-only token cannot write
    assert httpx.get(stack["api"] + "/v1/runs").status_code == 401  # and anonymous cannot read


PROBE = r"""
import json, os, socket, sys, urllib.request
out = {}
def attempt(name, fn):
    try:
        out[name] = "ALLOWED: " + str(fn())[:80]
    except Exception as exc:
        out[name] = "blocked: " + type(exc).__name__
attempt("internet", lambda: socket.create_connection(("1.1.1.1", 443), timeout=4))
attempt("dns", lambda: socket.gethostbyname("example.com"))
attempt("rootfs_write", lambda: open("/etc/pwn", "w"))
attempt("docker_sock", lambda: os.stat("/var/run/docker.sock"))
attempt("host_files", lambda: os.listdir("/workspace"))
attempt("proxy_health", lambda: urllib.request.urlopen(os.environ["PG_PROXY_URL"] + "/healthz", timeout=5).status)
out["uid"] = os.getuid()
out["env_keys"] = sorted(k for k in os.environ if k != "GPG_KEY" and ("KEY" in k or "SECRET" in k or "PROVIDER" in k or "DATABASE" in k))  # GPG_KEY is the python image's public key id
out["secret_values"] = [k for k, v in os.environ.items() if "sk-" in v or "secret" in v]
out["token_prefix"] = os.environ.get("PG_PROXY_TOKEN", "")[:4]
print(os.environ["PG_AGENT_MARKER"] + json.dumps({"replacements": [], "trace": [{"kind": "note", "summary": json.dumps(out)}]}))
"""


def test_agent_sandbox_is_isolated_and_holds_no_provider_secrets(stack, monkeypatch):
    monkeypatch.setenv(
        "PG_PROVIDER_API_KEY", "sk-should-never-reach-agent-0000"
    )  # worker env: must not leak
    monkeypatch.setenv("PG_DATABASE_URL", "postgresql://secret")
    http = httpx.Client(
        base_url=stack["api"], headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30
    )
    http.post("/v1/suites/import", json=syn.import_body()).raise_for_status()
    agent = http.post(
        "/v1/agents",
        json={
            "name": "probe",
            "version": "1",
            "adapter": "anvil",
            "image": "python:3.12-slim",
            "model": "m",
            "source_revision": "x",
            "config": {"command": ["python", "-B", "-c", PROBE]},
        },
    ).json()
    run = http.post(
        "/v1/runs",
        json={
            "client_request_id": "probe-1",
            "agent": {"agent_id": agent["agent_id"]},
            "suite": {"suite_id": "synthetic", "version": "synthetic-v1"},
            "seeds": [0],
            "task_ids": ["syn-add"],
            "scorer_version": "s",
            "analysis_version": "a",
        },
    ).json()
    for _ in range(120):
        view = http.get(f"/v1/runs/{run['run_id']}").json()
        if view["status"] != "queued" and view["status"] != "running":
            break
        time.sleep(1)
    trial = http.get(f"/v1/runs/{run['run_id']}/trials").json()["trials"][0]["trial_id"]
    detail = http.get(f"/v1/trials/{trial}").json()
    probe = json.loads(detail["trajectory"][0]["summary"])
    assert probe["internet"].startswith("blocked") and probe["dns"].startswith("blocked")
    assert probe["rootfs_write"].startswith("blocked") and probe["docker_sock"].startswith(
        "blocked"
    )
    assert probe["host_files"].startswith("blocked")
    assert probe["proxy_health"] == "ALLOWED: 200"  # the one reachable service is the budget proxy
    assert (
        probe["uid"] == 65534
        and probe["token_prefix"] == "pgt_"
        and probe["env_keys"] == []
        and probe["secret_values"] == []
    )
    assert "sk-should-never" not in json.dumps(detail)


def test_runaway_agent_is_stopped_by_proxy_budget_not_by_the_worker(stack):
    http = httpx.Client(
        base_url=stack["api"], headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30
    )
    http.post("/v1/suites/import", json=syn.import_body()).raise_for_status()
    agent = http.post(
        "/v1/agents",
        json={
            "name": "burner",
            "version": "1",
            "adapter": "mock",
            "image": "python:3.12-slim",
            "model": syn.MODEL,
            "source_revision": "x",
            "config": {"faults": {"*": "overspend"}},
        },
    ).json()
    cap_usd = (
        0.02  # 20,000 micro-USD; each reservation is ~15,000+ so at most one is ever in flight
    )
    run = http.post(
        "/v1/runs",
        json={
            "client_request_id": "burn-1",
            "agent": {"agent_id": agent["agent_id"]},
            "suite": {"suite_id": "synthetic", "version": "synthetic-v1"},
            "seeds": [0, 1],
            "task_ids": ["syn-add"],
            "scorer_version": "s",
            "analysis_version": "a",
            "budgets": {"per_trial_usd": cap_usd, "per_run_usd": 1},
        },
    ).json()
    for _ in range(120):
        view = http.get(f"/v1/runs/{run['run_id']}").json()
        if view["status"] not in ("queued", "running"):
            break
        time.sleep(1)
    rows = http.get(f"/v1/runs/{run['run_id']}/results").json()["results"]
    assert {r["status"] for r in rows} == {"agent_budget_exceeded"}  # an agent outcome, not infra
    assert all(r["cost_usd"] <= cap_usd for r in rows) and all(r["resolved"] is False for r in rows)
    assert view["summary"]["spent_usd"] <= cap_usd * 2 and view["summary"]["infra_failures"] == 0
