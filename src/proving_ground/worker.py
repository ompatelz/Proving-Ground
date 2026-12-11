"""Lease-holding worker: sandboxes the agent, captures its patch, scores in a fresh container.

Failure attribution: anything the agent controls (timeout, budget, crash, bad output, a patch
that fails the tests) is an agent-side status; Docker/engine/launch failures, lost leases and
worker shutdowns are infrastructure attempts that are retried and never counted against the agent.
"""

import dataclasses
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from proving_ground import bound_exec, budget, leases, patching, sandbox
from proving_ground.binding import parse_manifest
from proving_ground.contracts import Submission, fingerprint
from proving_ground.db import Conn, deployment_id, make_pool
from proving_ground.manifests import loads_task
from proving_ground.scorer import RUNNER_HASH, DockerScorer, Score


def _safe_limits(plan: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return bound_exec.effective_limits(plan)
    except ValueError:
        return None  # legacy plan below the supported minimum: already reported as scorer_error


MAX_DIFF_EVIDENCE = patching.MAX_DIFF_BYTES  # stored diff evidence is capped like an accepted diff


def _evidence_bytes(text: str) -> tuple[bytes, bool, bool]:
    """(bytes, transcoded, truncated) of retained text evidence. A lone surrogate (valid JSON, not
    valid UTF-8) is stored as a visible backslash escape instead of raising."""
    try:
        raw, transcoded = text.encode("utf-8"), False
    except UnicodeEncodeError:
        raw, transcoded = text.encode("utf-8", "backslashreplace"), True
    return raw[:MAX_DIFF_EVIDENCE], transcoded, len(raw) > MAX_DIFF_EVIDENCE


def _evidence(fmt: str, execution: str, artifacts: dict[str, dict[str, bool]]) -> dict[str, Any]:
    """Provenance for retained submission artifacts. The stored artifacts (and their sha256 in the
    artifacts table) are *evidence*; ``execution_sha256`` hashes the exact content that was applied
    and scored. ``artifacts`` records, per retained artifact, whether secrets were redacted from
    it, whether lone surrogates were escaped and whether it was truncated."""
    changed = any(flag for flags in artifacts.values() for flag in flags.values())
    return {
        "format": fmt,
        "execution_sha256": hashlib.sha256(execution.encode("utf-8", "surrogatepass")).hexdigest(),
        "redacted": any(flags.get("redacted") for flags in artifacts.values()),
        "artifact_content": "redacted_evidence" if changed else "verbatim",
        "artifacts": artifacts,
    }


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

    def _heartbeat(
        self,
        claim: dict[str, Any],
        done: threading.Event,
        stop: threading.Event,
        state: dict[str, str],
    ) -> None:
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

        threading.Thread(target=beat, daemon=True).start()

    @staticmethod
    def _resolve_plan_image(plan: dict[str, Any]) -> tuple[str | None, str]:
        """The effective image is always the task image; a plan naming a different scorer image
        (legacy metadata binding) is refused instead of silently running something else."""
        if plan["scorer"].get("image") not in (None, plan["image"]):
            return None, "plan declares a scorer image different from the executed task image"
        return bound_exec.resolve_image(plan["image"], plan["base_commit"])

    def _after_stop(self, claim: dict[str, Any], state: dict[str, str], started: float) -> None:
        if state["hb"] == "shutdown":
            return self._infra(claim, "worker shutdown")
        if state["hb"] == "cancel":
            return self._finish(claim, "cancelled", None, "run cancelled", [], {}, started)
        return  # fenced: the new lease holder owns the result

    def _after_stop_with(
        self,
        claim: dict[str, Any],
        state: dict[str, str],
        artifacts: dict[str, bytes],
        started: float,
        ledger: dict[str, int] | None,
    ) -> None:
        if state["hb"] == "cancel":
            return self._finish(
                claim, "cancelled", None, "run cancelled", [], artifacts, started, ledger
            )
        return self._after_stop(claim, state, started)

    def _rescore(
        self,
        claim: dict[str, Any],
        first: Score,
        call: Callable[[], Score],
        state: dict[str, str],
        secrets: tuple[str, ...],
        environment: Callable[[], str],
    ) -> list[dict[str, Any]]:
        """Optional bounded scorer reruns (run option ``scorer_reruns``, at most 3): score the same
        frozen submission again in fresh containers. Returns the observations for the caller to hand
        to the authoritative completion (nothing is kept on the worker, so a fenced, cancelled or
        retried attempt can never leave or inherit any). The first score is and stays authoritative.
        All reruns together get at most one extra ``score_timeout_s`` of wall time."""
        n = int(claim["spec"].get("scorer_reruns", 0))
        if n <= 0 or first.outcome not in ("completed", "scorer_timeout"):
            return []
        budget_s = float(claim["spec"]["budgets"]["score_timeout_s"])
        deadline = time.monotonic() + budget_s
        obs: list[dict[str, Any]] = []
        for i in range(1, n + 1):
            if state["hb"] != "ok" or time.monotonic() >= deadline:
                break  # cancelled, fenced, shutting down or out of rerun time: report incomplete
            began = time.monotonic()
            env = environment()  # resolved at scoring time: a moved tag is visible per observation
            score = call()
            cases = [(c.name, c.status) for c in score.cases]
            shown = [[sandbox.redact(n_, secrets), sandbox.redact(s_, secrets)] for n_, s_ in cases]
            obs.append(
                {
                    "rerun_no": i,
                    "outcome": score.outcome,
                    "resolved": score.resolved,
                    "cases": shown,
                    "cases_digest": fingerprint(sorted(cases)),  # canonical identity, unredacted
                    "redacted": shown != [list(c) for c in cases],
                    "environment": env,
                    "detail": sandbox.redact(score.detail, secrets)[:500],
                    "duration_ms": int((time.monotonic() - began) * 1000),
                }
            )
        return obs

    @staticmethod
    def _resolve_image_id(image: str) -> str:
        """Immutable local image ID the scorer tag resolves to right now ('' if it does not).
        Never cached: it is used to PIN the image before scoring, not to describe it afterwards."""
        try:
            found = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", image],
                capture_output=True, text=True, check=False, timeout=30,
            )  # fmt: skip
            return found.stdout.strip() if found.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def _control_attempt(
        self,
        claim: dict[str, Any],
        done: threading.Event,
        plan: dict[str, Any],
        control: str,
        started: float,
    ) -> None:
        """Trusted control: no agent container. ``gold`` submits the hidden gold patch, ``empty``
        submits nothing; both are scored exactly like an agent submission."""
        stop, state = threading.Event(), {"hb": "ok"}
        self._heartbeat(claim, done, stop, state)
        runnable, why = self._resolve_plan_image(plan)
        if runnable is None:
            return self._finish(claim, "scorer_error", None, why, [], {}, started)
        score = self._score_bound(claim, plan, runnable, None, control == "gold", stop)
        if state["hb"] != "ok":
            return self._after_stop(claim, state, started)
        self._finish_bound(claim, plan, score, {}, started, None, f"control_{control}")

    def _control_unbound(
        self,
        claim: dict[str, Any],
        done: threading.Event,
        task: Any,
        control: str,
        started: float,
    ) -> None:
        """Trusted control for an unbound suite: no agent container. ``gold`` submits the gold
        replacements stored at import, ``empty`` submits nothing; both go through the normal scorer."""
        stop, state = threading.Event(), {"hb": "ok"}
        self._heartbeat(claim, done, stop, state)
        reps: list[list[str]] = []
        if control == "gold":
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT replacements FROM suite_control_gold g JOIN runs r ON"
                    " (r.suite_id, r.suite_version) = (g.suite_id, g.version)"
                    " WHERE r.run_id=%s AND g.task_id=%s",
                    (claim["run_id"], task.task_id),
                ).fetchone()
            if row is None:
                return self._finish(
                    claim, "scorer_error", None, "no gold stored for this task", [], {}, started
                )
            reps = row["replacements"]
        self._score_unbound(claim, task, reps, {}, state, started, None)

    def _apply_diff(
        self,
        claim: dict[str, Any],
        plan: dict[str, Any] | None,
        task: Any,
        diff: str,
        baseline: dict[str, str],
    ) -> patching.AppliedPatch:
        """Apply a pg-unified-diff/1 submission to the exported baseline (PatchError if invalid)."""
        if plan is None:  # synthetic task: only its declared writable files, modifications only
            return patching.apply_diff(
                diff, baseline, allowed=set(task.writable_paths), allow_add_delete=False
            )
        with self.pool.connection() as conn:
            hidden = conn.execute(
                "SELECT test_patch, test_files FROM task_hidden"
                " WHERE suite_id=%s AND version=%s AND task_id=%s",
                (claim["suite_id"], claim["suite_version"], claim["task_id"]),
            ).fetchone()
        return patching.apply_diff(diff, baseline, protected=patching.protected_paths(hidden or {}))

    def _score_bound(
        self,
        claim: dict[str, Any],
        plan: dict[str, Any],
        runnable: str,
        reps: list[list[str]] | None,
        gold: bool,
        stop: threading.Event,
        deletions: list[str] | None = None,
        creations: list[str] | None = None,
    ) -> Score:
        with self.pool.connection() as conn:
            hidden = conn.execute(
                "SELECT gold_patch, test_patch, test_files FROM task_hidden"
                " WHERE suite_id=%s AND version=%s AND task_id=%s",
                (claim["suite_id"], claim["suite_version"], claim["task_id"]),
            ).fetchone()
        if hidden is None or (gold and not hidden["gold_patch"]):
            return Score("scorer_error", None, "no hidden gold patch recorded for this task")
        timeout = min(
            int(plan["limits"]["timeout_s"]), int(claim["spec"]["budgets"]["score_timeout_s"])
        )
        score, _ = bound_exec.score_bound(
            runnable,
            plan,
            hidden,
            replacements=reps,
            deletions=deletions,
            creations=creations,
            gold=gold,
            name=f"pg-score-{claim['trial_id'][:12]}-{claim['attempt_no']}-{uuid.uuid4().hex[:6]}",
            labels={
                "pg.managed": "1",
                "pg.deployment": self.deployment,
                "pg.attempt": f"{claim['trial_id']}/{claim['attempt_no']}",
            },
            stop=stop,
            timeout_s=timeout,
        )
        return score

    def _finish_bound(
        self,
        claim: dict[str, Any],
        plan: dict[str, Any],
        score: Score,
        artifacts: dict[str, bytes],
        started: float,
        ledger: dict[str, int] | None,
        role: str,
        agent_limits: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
        reruns: list[dict[str, Any]] | None = None,
    ) -> None:
        cases = [{"name": c.name, "status": c.status} for c in score.cases]
        artifacts["score"] = json.dumps(
            {"outcome": score.outcome, "detail": score.detail, "cases": cases}
        ).encode()
        extra = {
            "plan_hash": claim["task_hash"],
            "task_image": plan["image"],
            "bound_scorer": plan["scorer"],
            "submission_role": role,
            "effective_image": plan["image"],
            "scorer_effective_limits": _safe_limits(plan),
            "agent_effective_limits": agent_limits,  # None for trusted controls (no agent)
        }
        if evidence:
            extra["submission_evidence"] = evidence
        if score.outcome == "infra_error":
            return self._infra(claim, score.detail)
        if score.outcome == "scorer_error":
            return self._finish(
                claim, "scorer_error", None, score.detail, cases, artifacts, started, ledger,
                extra=extra,
            )  # fmt: skip
        if score.outcome == "invalid_submission":
            return self._finish(
                claim, "agent_error", False, f"invalid submission: {score.detail}", cases,
                artifacts, started, ledger, extra=extra,
            )  # fmt: skip
        self._finish(
            claim, "completed", bool(score.resolved), score.detail, cases, artifacts, started,
            ledger, score=score.outcome, extra=extra, reruns=reruns,
        )  # fmt: skip

    def _execute(self, claim: dict[str, Any]) -> None:
        done = threading.Event()  # keeps the heartbeat alive through scoring and completion too
        try:
            self._attempt(claim, done)
        finally:
            done.set()

    def _attempt(self, claim: dict[str, Any], done: threading.Event) -> None:
        started = time.monotonic()
        plan = parse_manifest(claim["manifest"])
        if plan is None:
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
        elif fingerprint(plan) != claim["task_hash"]:
            return self._finish(
                claim,
                "scorer_error",
                None,
                "stored plan no longer matches its hash",
                [],
                {},
                started,
            )
        with self.pool.connection() as conn:
            agent = conn.execute(
                "SELECT * FROM agents WHERE agent_id=%s", (claim["agent_id"],)
            ).fetchone()
            assert agent is not None
        control = (
            agent["adapter"].removeprefix("control_")
            if agent["adapter"].startswith("control_")
            else ""
        )
        if plan is not None and control:
            return self._control_attempt(claim, done, plan, control, started)
        if control:
            return self._control_unbound(claim, done, task, control, started)
        with self.pool.connection() as conn:
            token = budget.issue_credential(
                conn, claim["trial_id"], claim["attempt_no"], claim["timeout_s"] + 60
            )
        spec = claim["spec"]
        marker = f"PG_AGENT:{uuid.uuid4().hex}:"
        stop, state = threading.Event(), {"hb": "ok"}
        self._heartbeat(claim, done, stop, state)
        labels = {"pg.managed": "1", "pg.deployment": self.deployment}
        why_not = bound_exec.image_volume_error(agent["image"])
        agent_limits, agent_timeout = spec["limits"], claim["timeout_s"]
        if not why_not and plan is not None:
            try:
                agent_limits, agent_timeout = bound_exec.agent_limits(
                    spec["limits"], plan, claim["timeout_s"]
                )
            except ValueError as exc:
                why_not = str(exc)
        if why_not:
            return self._finish(claim, "scorer_error", None, why_not, [], {}, started)
        runnable = ""
        baseline: dict[str, str] = {}
        if plan is None:
            baseline = dict(task.files)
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
        else:
            resolved, why = self._resolve_plan_image(plan)
            if resolved is None:
                return self._finish(claim, "scorer_error", None, why, [], {}, started)
            runnable = resolved
            exported = bound_exec.export_repo(
                runnable,
                name=f"pg-export-{claim['trial_id'][:12]}-{claim['attempt_no']}-{uuid.uuid4().hex[:6]}",
                labels={**labels, "pg.attempt": f"{claim['trial_id']}/{claim['attempt_no']}"},
                plan=plan,
                stop=stop,
            )
            if state["hb"] != "ok":
                return self._after_stop(claim, state, started)
            if exported.error.startswith("scorer_error:"):
                return self._finish(claim, "scorer_error", None, exported.error, [], {}, started)
            if exported.error:
                return self._infra(claim, exported.error)
            baseline = exported.files
            bundle = json.dumps(
                {
                    "task": {
                        "task_id": plan["task_id"],
                        "issue": plan["issue_text"],  # hints, gold and tests never leave the host
                        "writable_paths": sorted(exported.files),
                        "files": exported.files,
                    },
                    "seed": claim["seed"],
                    "attempt_no": claim["attempt_no"],
                    "config": agent["config"],
                }
            )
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
            limits=agent_limits,
            timeout_s=agent_timeout,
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
            submission, trace = sandbox.parse_submission(run.result_lines[0], marker, (token,))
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
        deletions: list[str] = []
        creations: list[str] = []
        secrets = (token,)  # the attempt's proxy credential, known to the agent: never retained
        if isinstance(
            submission, str
        ):  # versioned unified diff: applied here, exactly or not at all
            execution, fmt = submission, "unified_diff"
            shown = sandbox.redact(submission, secrets)
            raw, transcoded, truncated = _evidence_bytes(shown)
            artifacts["submission_diff"] = raw
            diff_flags = {
                "redacted": shown != submission,
                "transcoded": transcoded,
                "truncated": truncated,
            }
            try:
                applied = self._apply_diff(
                    claim, plan, task if plan is None else None, submission, baseline
                )
            except patching.PatchError as exc:
                artifacts["trace"] = json.dumps(trace).encode()
                return self._finish(
                    claim, "agent_error", False,
                    sandbox.redact(f"invalid submission: {exc}", secrets)[:500], [], artifacts,
                    started, ledger,
                    evidence=_evidence(fmt, execution, {"submission_diff": diff_flags}),
                )  # fmt: skip
            reps, deletions, creations = applied.replacements, applied.deletions, applied.creations
        else:
            reps = submission
            execution, fmt = json.dumps(reps, sort_keys=True), "replacements"
            diff_flags = None
        # scoring above/below uses the original `reps`; retained artifacts are redacted evidence
        shown_reps = [[sandbox.redact(p, secrets), sandbox.redact(c, secrets)] for p, c in reps]
        flags = {"patch": {"redacted": shown_reps != reps}}
        if diff_flags is not None:
            flags["submission_diff"] = diff_flags
        evidence = _evidence(fmt, execution, flags)
        artifacts["patch"] = json.dumps(shown_reps, sort_keys=True).encode()
        artifacts["trace"] = json.dumps(trace).encode()
        if plan is not None:
            if state["hb"] != "ok":
                return self._after_stop_with(claim, state, artifacts, started, ledger)
            bound_score = self._score_bound(
                claim, plan, runnable, reps, False, stop, deletions, creations
            )
            if state["hb"] != "ok":
                return self._after_stop_with(claim, state, artifacts, started, ledger)
            reruns = self._rescore(
                claim,
                bound_score,
                lambda: self._score_bound(
                    claim, plan, runnable, reps, False, stop, deletions, creations
                ),
                state,
                secrets,
                lambda: f"{plan['image']}||{bound_exec.RUNNER_HASH}",  # digest-pinned image
            )
            bound_score = dataclasses.replace(
                bound_score, detail=sandbox.redact(bound_score.detail, secrets)
            )
            return self._finish_bound(
                claim, plan, bound_score, artifacts, started, ledger, "agent", agent_limits,
                evidence, reruns,
            )  # fmt: skip
        assert task is not None
        self._score_unbound(claim, task, reps, artifacts, state, started, ledger, secrets, evidence)

    def _score_unbound(
        self,
        claim: dict[str, Any],
        task: Any,
        reps: list[list[str]],
        artifacts: dict[str, bytes],
        state: dict[str, str],
        started: float,
        ledger: dict[str, int] | None,
        secrets: tuple[str, ...] = (),
        evidence: dict[str, Any] | None = None,
    ) -> None:
        spec = claim["spec"]
        # Fresh trusted container; the agent sandbox is already gone (--rm) and shared nothing.
        # Pin the scorer image by immutable ID BEFORE the first score and use that ID for the first
        # score and every rerun: a tag that moves mid-trial can neither change what runs nor be
        # misreported afterwards. The configured tag is kept separately in provenance.
        pinned = self._resolve_image_id(self.scorer_image)
        if not pinned:
            return self._infra(claim, f"scorer image {self.scorer_image} is not present locally")
        scorer = DockerScorer(pinned, int(spec["budgets"]["score_timeout_s"]))
        score = scorer.score(task, Submission(tuple((p, c) for p, c in reps)))
        submission = Submission(tuple((p, c) for p, c in reps))
        reruns = self._rescore(
            claim,
            score,
            lambda: scorer.score(task, submission),
            state,
            secrets,
            lambda: f"{self.scorer_image}|{pinned}|{RUNNER_HASH}",
        )
        score = dataclasses.replace(score, detail=sandbox.redact(score.detail, secrets))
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
                evidence=evidence,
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
            evidence=evidence,
            reruns=reruns,
            scorer_id=pinned,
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
        extra: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
        reruns: list[dict[str, Any]] | None = None,
        scorer_id: str = "",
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
            "scorer_image_id": scorer_id,  # the ID that actually executed; '' if nothing was scored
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
        if evidence:
            provenance["submission_evidence"] = evidence
        if extra:  # image-bound tasks: the identity of what actually scored the trial
            provenance |= extra
            provenance["scorer_image"] = extra["task_image"]
            provenance["scorer_runner_hash"] = bound_exec.RUNNER_HASH
            provenance["scorer_image_id"] = ""  # bound images are digest-pinned
        with self.pool.connection() as conn:  # one transaction: result and observations or neither
            outcome = leases.complete(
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
            if outcome == "recorded":  # append-only observations beside the authoritative result
                for o in reruns or []:
                    conn.execute(
                        "INSERT INTO scorer_reruns (trial_id, attempt_no, rerun_no, outcome,"
                        " resolved, cases, cases_digest, redacted, environment, detail, duration_ms)"
                        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            claim["trial_id"],
                            claim["attempt_no"],
                            o["rerun_no"],
                            o["outcome"],
                            o["resolved"],
                            Jsonb(o["cases"]),
                            o["cases_digest"],
                            o["redacted"],
                            o["environment"],
                            o["detail"],
                            o["duration_ms"],
                        ),
                    )
