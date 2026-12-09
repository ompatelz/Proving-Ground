"""Lease-holding worker: sandboxes the agent, captures its patch, scores in a fresh container.

Failure attribution: anything the agent controls (timeout, budget, crash, bad output, a patch
that fails the tests) is an agent-side status; Docker/engine/launch failures, lost leases and
worker shutdowns are infrastructure attempts that are retried and never counted against the agent.
"""

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

import psycopg
from psycopg_pool import ConnectionPool

from proving_ground import budget, leases, sandbox
from proving_ground.contracts import Submission
from proving_ground.db import Conn, deployment_id, make_pool
from proving_ground.manifests import loads_task
from proving_ground.scorer import RUNNER_HASH, DockerScorer


def code_commit() -> str:
    if os.environ.get("PG_CODE_COMMIT"):
        return os.environ["PG_CODE_COMMIT"]
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5, check=False
            ).stdout.strip()
            or "unknown"
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


class Worker:
    def __init__(
        self,
        pool: ConnectionPool[Conn] | None = None,
        *,
        worker_id: str | None = None,
        lease_s: int = 30,
        poll_s: float = 0.5,
        agent_network: str | None = None,
        proxy_url: str | None = None,
        scorer_image: str = "python:3.12-slim",
        scorer_timeout: int = 30,
    ) -> None:
        self.pool = pool or make_pool()
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_s, self.poll_s = lease_s, poll_s
        self.agent_network = agent_network or os.environ.get("PG_AGENT_NETWORK")
        self.proxy_url = proxy_url or os.environ.get("PG_AGENT_PROXY_URL")
        self.scorer_image, self.scorer_timeout = scorer_image, scorer_timeout
        self.shutdown = threading.Event()
        self._commit = code_commit()
        self._last_sweep = 0.0
        with self.pool.connection() as conn:
            self.deployment = deployment_id(conn)

    # -- lifecycle -----------------------------------------------------------------------------
    def run(self, slots: int = 1) -> None:
        threads = [threading.Thread(target=self._loop, name=f"slot-{i}") for i in range(slots)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def _loop(self) -> None:
        while not self.shutdown.is_set():
            try:
                busy = self.run_once()
            except (
                psycopg.Error,
                OSError,
            ) as exc:  # DB blip, deadlock victim, engine hiccup: retry
                print(f"worker loop error: {type(exc).__name__}", file=sys.stderr, flush=True)
                busy = False
            if not busy:
                self.shutdown.wait(self.poll_s)

    def run_once(self) -> bool:
        """Claim and execute one trial. Returns False when there was nothing to do."""
        if not sandbox.docker_ready():
            return False  # never burn attempts while the engine is down
        self._sweep()
        with self.pool.connection() as conn:
            claim = leases.claim(conn, self.worker_id, self.lease_s)
        if claim is None:
            return False
        try:
            self._execute(claim)
        except leases.Fenced:
            pass  # lost the lease mid-flight; the new holder owns the trial
        except Exception as exc:  # noqa: BLE001 - report as retryable infra, never an agent fault
            self._infra(claim, f"worker exception: {type(exc).__name__}: {exc}")
        return True

    def _sweep(self) -> None:
        """Remove agent containers whose attempt is no longer live (e.g. their worker was killed)."""
        if time.monotonic() - self._last_sweep < 5:
            return
        self._last_sweep = time.monotonic()
        try:
            containers = sandbox.list_managed_containers(self.deployment)
        except (OSError, subprocess.TimeoutExpired):
            return
        with self.pool.connection() as conn:
            for name, label in containers:
                trial, _, number = label.rpartition("/")
                row = conn.execute(
                    "SELECT status FROM attempts WHERE trial_id=%s AND attempt_no=%s",
                    (trial, int(number) if number.isdigit() else -1),
                ).fetchone()
                if row is None or row["status"] != "running":
                    sandbox.remove_container(name)

    # -- one attempt ---------------------------------------------------------------------------
    def _infra(self, claim: dict[str, Any], detail: str) -> None:
        detail = sandbox.redact(detail)[:300]  # exception text may carry DSNs, tokens or paths
        try:
            with self.pool.connection() as conn:
                budget.close_attempt(conn, claim["trial_id"], claim["attempt_no"])
                leases.fail_attempt(
                    conn, claim["trial_id"], claim["attempt_no"], claim["token"], detail
                )
        except leases.Fenced:
            pass

    def _execute(self, claim: dict[str, Any]) -> None:
        done = threading.Event()  # keeps the heartbeat alive through scoring and completion too
        try:
            self._attempt(claim, done)
        finally:
            done.set()

    def _attempt(self, claim: dict[str, Any], done: threading.Event) -> None:
        started = time.monotonic()
        task = loads_task(claim["manifest"])
        if task.digest != claim["task_hash"]:
            return self._finish(
                claim,
                "scorer_error",
                None,
                "stored task no longer matches its hash",
                [],
                {},
                started,
            )
        with self.pool.connection() as conn:
            agent = conn.execute(
                "SELECT * FROM agents WHERE agent_id=%s", (claim["agent_id"],)
            ).fetchone()
            assert agent is not None
            token = budget.issue_credential(
                conn, claim["trial_id"], claim["attempt_no"], claim["timeout_s"] + 60
            )
        spec = claim["spec"]
        marker = f"PG_AGENT:{uuid.uuid4().hex}:"
        bundle = json.dumps(
            {
                "task": {
                    "task_id": task.task_id,
                    "issue": task.issue,
                    "writable_paths": list(task.writable_paths),
                    "files": dict(task.files),
                },  # scorer text is deliberately absent
                "seed": claim["seed"],
                "attempt_no": claim["attempt_no"],
                "config": agent["config"],
            }
        )
        stop, state = threading.Event(), {"hb": "ok"}

        def beat() -> None:
            while not done.wait(max(self.lease_s / 3, 0.2)):
                if self.shutdown.is_set():
                    state["hb"] = "shutdown"
                    stop.set()
                    return
                try:
                    with self.pool.connection() as conn:
                        result = leases.heartbeat(
                            conn, claim["trial_id"], claim["token"], self.lease_s
                        )
                except psycopg.Error:
                    continue  # transient DB error: keep working, lease expiry is the safety net
                if result != "ok":
                    state["hb"] = result
                    stop.set()
                    return

        hb = threading.Thread(target=beat, daemon=True)
        hb.start()
        run = sandbox.run_agent(
            name=f"pg-agent-{claim['trial_id'][:12]}-{claim['attempt_no']}-{uuid.uuid4().hex[:6]}",
            labels={
                "pg.managed": "1",
                "pg.deployment": self.deployment,
                "pg.attempt": f"{claim['trial_id']}/{claim['attempt_no']}",
            },
            image=agent["image"],
            command=sandbox.agent_command(agent["adapter"], agent["config"]),
            bundle=bundle,
            env={
                "PG_PROXY_URL": self.proxy_url or "",
                "PG_PROXY_TOKEN": token,
                "PG_ATTEMPT_NO": str(claim["attempt_no"]),
            },
            marker=marker,
            network=self.agent_network if self.proxy_url else None,
            limits=spec["limits"],
            timeout_s=claim["timeout_s"],
            stop=stop,
        )
        with self.pool.connection() as conn:
            ledger = budget.close_attempt(conn, claim["trial_id"], claim["attempt_no"])
        if state["hb"] in ("fenced", "shutdown"):
            if state["hb"] == "shutdown":
                self._infra(claim, "worker shutdown")
            return  # fenced: we are a zombie; discard everything
        artifacts: dict[str, bytes] = {}
        log = sandbox.redact(run.log_tail, (token,)).encode()
        artifacts["agent_log"] = log
        if state["hb"] == "cancel" or run.outcome == "stopped":
            return self._finish(
                claim, "cancelled", None, "run cancelled", [], artifacts, started, ledger
            )
        if run.outcome == "launch_failed":
            return self._infra(claim, "docker could not launch the agent sandbox")
        if run.outcome == "timeout":
            return self._finish(
                claim,
                "agent_timeout",
                False,
                f"agent exceeded {claim['timeout_s']}s",
                [],
                artifacts,
                started,
                ledger,
            )
        if run.exit_code != 0 or not run.result_lines:
            status = "agent_budget_exceeded" if ledger["denied"] else "agent_error"
            return self._finish(
                claim, status, False, f"agent exit={run.exit_code}", [], artifacts, started, ledger
            )
        try:
            reps, trace = sandbox.parse_result(run.result_lines[0], marker, (token,))
        except ValueError as exc:
            return self._finish(
                claim,
                "agent_error",
                False,
                f"invalid agent output: {exc}",
                [],
                artifacts,
                started,
                ledger,
            )
        artifacts["patch"] = json.dumps(reps, sort_keys=True).encode()
        artifacts["trace"] = json.dumps(trace).encode()
        # Fresh trusted container; the agent sandbox is already gone (--rm) and shared nothing.
        scorer = DockerScorer(self.scorer_image, int(spec["budgets"]["score_timeout_s"]))
        score = scorer.score(task, Submission(tuple((p, c) for p, c in reps)))
        if state["hb"] == "fenced":
            return  # lost the lease while scoring: the new holder's result is the only one
        if state["hb"] == "shutdown":
            return self._infra(claim, "worker shutdown")
        if state["hb"] == "cancel":
            return self._finish(
                claim, "cancelled", None, "run cancelled", [], artifacts, started, ledger
            )
        cases = [{"name": c.name, "status": c.status} for c in score.cases]
        artifacts["score"] = json.dumps(
            {"outcome": score.outcome, "detail": score.detail, "cases": cases}
        ).encode()
        if score.outcome == "infra_error":
            return self._infra(claim, score.detail)
        if score.outcome == "invalid_submission":
            return self._finish(
                claim,
                "agent_error",
                False,
                f"invalid submission: {score.detail}",
                cases,
                artifacts,
                started,
                ledger,
            )
        # completed or scorer_timeout (the latter mirrors the evidence store: unresolved, agent-side)
        self._finish(
            claim,
            "completed",
            bool(score.resolved),
            score.detail,
            cases,
            artifacts,
            started,
            ledger,
            score=score.outcome,
        )

    def _finish(
        self,
        claim: dict[str, Any],
        status: str,
        resolved: bool | None,
        detail: str,
        cases: Any,
        artifacts: dict[str, bytes],
        started: float,
        ledger: dict[str, int] | None = None,
        score: str = "",
    ) -> None:
        agent_id = claim["agent_id"]
        provenance = {
            "agent_id": agent_id,
            "suite": f"{claim['suite_id']}@{claim['suite_version']}",
            "task_id": claim["task_id"],
            "task_hash": claim["task_hash"],
            "seed": claim["seed"],
            "attempt_no": claim["attempt_no"],
            "worker_id": self.worker_id,
            "scorer_image": self.scorer_image,
            "declared_scorer_version": claim["spec"]["scorer_version"],
            "scorer_runner_hash": RUNNER_HASH,
            "scorer_outcome": score,
            "overspend_micro": (ledger or {}).get("overspend", 0),
            "code_commit": self._commit,
            "pricing_table": os.environ.get("PG_PRICING_TABLE", "mock-synthetic-2026-12-09"),
            "limits": claim["spec"]["limits"],
            "budgets": claim["spec"]["budgets"],
            "synthetic_or_observed": os.environ.get("PG_RESULT_KIND", "unspecified"),
        }
        with self.pool.connection() as conn:
            leases.complete(
                conn,
                claim["trial_id"],
                claim["attempt_no"],
                claim["token"],
                status,
                resolved,
                detail,
                cases,
                provenance,
                {k: v[:1_000_000] for k, v in artifacts.items()},
                int((time.monotonic() - started) * 1000),
            )
