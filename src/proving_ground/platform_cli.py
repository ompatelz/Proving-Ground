"""Platform commands: migrate, serve (API), proxy, worker, demo. Dispatched from ``cli.main``."""

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

COMMANDS = ("migrate", "serve", "proxy", "worker", "demo")


def _serve(app: str, port: int, host: str) -> int:
    import uvicorn

    uvicorn.run(app, host=host, port=port, factory=True, log_level="info")
    return 0


def demo(api: str, token: str, out: Path | None, timeout_s: float, fresh: bool) -> dict[str, Any]:
    """Register the synthetic suite and three agents, run them through the API, collect results."""
    from proving_ground import synthetic_suite as syn

    headers = {"Authorization": f"Bearer {token}"}
    tag = uuid.uuid4().hex[:6] if fresh else "demo"
    with httpx.Client(base_url=api, headers=headers, timeout=30) as http:

        def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
            r = http.post(path, json=body)
            r.raise_for_status()
            return r.json()  # type: ignore[no-any-return]

        post("/v1/suites/import", syn.import_body(controls_policy="required"))
        syn.run_trusted_controls(http, timeout_s=timeout_s)  # real gold/empty runs, not flags
        base = {"image": "python:3.12-slim", "model": syn.MODEL, "source_revision": "synthetic"}
        agents = {
            "mock-gold": post(
                "/v1/agents",
                {
                    "name": "mock-gold",
                    "version": "1",
                    "adapter": "mock",
                    **base,
                    "config": {"patches": syn.gold_patches(), "llm_calls": 1},
                },
            ),
            "mock-empty": post(
                "/v1/agents",
                {"name": "mock-empty", "version": "1", "adapter": "mock", **base, "config": {}},
            ),
            "naive-baseline": post(
                "/v1/agents",
                {
                    "name": "naive-baseline",
                    "version": "1",
                    "adapter": "naive",
                    **base,
                    "config": {"model": syn.MODEL},
                },
            ),
        }
        runs = {
            name: post(
                "/v1/runs",
                {
                    "client_request_id": f"demo-{name}-{tag}",
                    "agent": {"agent_id": a["agent_id"]},
                    "suite": {"suite_id": "synthetic", "version": "synthetic-v1"},
                    "seeds": [0, 1],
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
            for name, a in agents.items()
        }
        deadline = time.monotonic() + timeout_s
        while True:
            views = {n: http.get(f"/v1/runs/{r['run_id']}").json() for n, r in runs.items()}
            if all(v["status"] in ("completed", "failed", "cancelled") for v in views.values()):
                break
            if time.monotonic() > deadline:
                raise TimeoutError("demo runs did not finish in time (is a worker running?)")
            time.sleep(1)
        report = {
            "synthetic": True,
            "note": "synthetic harness validation only; not a benchmark or agent-quality result",
            "runs": {
                n: http.get(f"/v1/runs/{r['run_id']}/results").json() for n, r in runs.items()
            },
        }
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="proving-ground")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--slots", type=int, default=1, help="worker: concurrent trials in this process"
    )
    parser.add_argument("--lease-seconds", type=int, default=30)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--output", type=Path, default=Path("artifacts/platform-demo.json"))
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args(argv)
    if args.command == "migrate":
        from proving_ground.db import migrate

        print(json.dumps({"applied": migrate()}))
        return 0
    if args.command == "serve":
        return _serve("proving_ground.api:app_from_env", args.port, args.host)
    if args.command == "proxy":
        return _serve("proving_ground.proxy:app_from_env", args.port, args.host)
    if args.command == "worker":
        import signal

        from proving_ground.worker import Worker

        worker = Worker(lease_s=args.lease_seconds)
        signal.signal(signal.SIGINT, lambda *_: worker.shutdown.set())
        signal.signal(signal.SIGTERM, lambda *_: worker.shutdown.set())
        print(f"worker {worker.worker_id} started", file=sys.stderr, flush=True)
        worker.run(args.slots)
        return 0
    token = os.environ.get("PG_API_TOKEN", "")
    report = demo(args.api, token, args.output, args.timeout, fresh=True)
    print(json.dumps({n: r["summary"] for n, r in report["runs"].items()}, indent=2))
    return 0
