"""Bind verified importer output (pg-suite/1) to immutable, pinned execution plans.

What this does and does not establish:
- The suite must pass ``importers.verify_suite`` and the caller (holder of the write token) must
  state the ``suite_hash`` they trust. Unkeyed hashes prove consistency, not authorship: the write
  token is the trust anchor, and it is recorded as ``bound_by``.
- Every task needs an image pinned by digest and a scoring command; a trusted scorer identity
  (digest-pinned image) is recorded per suite. Gold/test material goes to ``task_hidden`` only.
- Executing bound tasks (materialising the repo, running agents against it) is NOT implemented:
  ``create_run`` on a bound suite returns 501 rather than pretending.
"""

import json
import re
from typing import Any

from psycopg.types.json import Jsonb

from proving_ground.contracts import fingerprint
from proving_ground.db import Conn
from proving_ground.importers import ImportError_, verify_suite
from proving_ground.registry import Conflict, RegistryError, create_run, run_view

IMAGE_DIGEST = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64}$")
BIND_KEYS = {"suite", "expected_suite_hash", "images", "scorer"}


CASE_STATUSES = frozenset({"passed", "failed", "error", "skipped"})


def _names(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(n, str) and n for n in value):
        raise ValueError(f"{what} must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise ValueError(f"{what} contains duplicates")
    return value


def evaluate_cases(fail_to_pass: Any, pass_to_pass: Any, cases: Any) -> dict[str, Any]:
    """Enforce the case sets. Resolved only if every F2P and P2P case is present and passed;
    missing, skipped, errored or failed required cases are never success. Malformed input
    (duplicate or invalid names, unknown statuses, empty or overlapping required sets) raises
    ValueError instead of being silently collapsed."""
    f2p, p2p = _names(fail_to_pass, "fail_to_pass"), _names(pass_to_pass, "pass_to_pass")
    if not f2p:
        raise ValueError("fail_to_pass must be non-empty")
    if set(f2p) & set(p2p):
        raise ValueError("fail_to_pass and pass_to_pass overlap")
    if not isinstance(cases, list):
        raise ValueError("cases must be a list")
    status: dict[str, str] = {}
    for c in cases:
        if not isinstance(c, dict) or set(c) != {"name", "status"}:
            raise ValueError("each case needs exactly name and status")
        name, st = c["name"], c["status"]
        if not isinstance(name, str) or not name:
            raise ValueError("invalid case name")
        if not isinstance(st, str) or st not in CASE_STATUSES:
            raise ValueError(f"invalid case status {st!r}")
        if name in status:
            raise ValueError(f"duplicate case name {name!r}")
        status[name] = st
    required = [*f2p, *p2p]
    missing = sorted(n for n in required if n not in status)
    bad = sorted(n for n in required if n in status and status[n] != "passed")
    return {
        "resolved": not missing and not bad,
        "missing": missing,
        "not_passed": bad,
        "f2p_total": len(f2p),
        "p2p_total": len(p2p),
    }


# 128 MB: /tmp (32) + the /work scratch tmpfs (memory/2 - 32) are RAM and must leave headroom
MIN_LIMITS = {"memory_mb": 128, "cpu_count": 0.1, "pids": 8, "timeout_s": 1}
MAX_LIMITS = {"memory_mb": 4096, "cpu_count": 4.0, "pids": 1024}


def check_limits(limits: dict[str, Any]) -> None:
    """Declared caps are run as declared (lowered only above a server ceiling); caps the
    runtime cannot honour are rejected instead of silently raised."""
    for key, floor in MIN_LIMITS.items():
        if limits[key] < floor:
            raise ValueError(f"limits.{key}={limits[key]} is below the supported minimum {floor}")


def parse_manifest(manifest: str) -> dict[str, Any] | None:
    """The plan if ``manifest`` is a bound-task manifest, else None (a synthetic task)."""
    if not manifest.startswith('{"kind":"bound"'):
        return None
    plan = json.loads(manifest)["plan"]
    assert isinstance(plan, dict)
    return plan


def dump_manifest(plan: dict[str, Any], plan_hash: str) -> str:
    return json.dumps(
        {"kind": "bound", "plan_hash": plan_hash, "plan": plan}, separators=(",", ":")
    )


def _plan(task: dict[str, Any], image: str, scorer: dict[str, Any]) -> dict[str, Any]:
    sc, env = task["scoring"], task["environment"]
    command = sc["command"] or scorer["command"]
    if not sc["fail_to_pass"]:
        raise RegistryError(f"task {task['task_id']}: fail_to_pass must be non-empty")
    return {
        "task_id": task["task_id"],
        "repo": task["repo"],
        "base_commit": task["base_commit"],
        "issue_text": task["issue_text"],  # the agent-visible problem statement
        "hints_included": False,  # hints_text is deliberately not carried into plans
        "setup_commit": env["setup_commit"],
        "image": image,
        "setup_steps": env["setup_steps"],
        "tags": task["tags"],
        "limits": task["limits"],
        "scoring": {
            "command": command,
            "command_source": "task" if sc["command"] else "binding",
            "fail_to_pass": sc["fail_to_pass"],
            "pass_to_pass": sc["pass_to_pass"],
        },
        # scoring always runs in the task image; this records the effective image, not a claim
        "scorer": {"id": scorer["id"], "image": image, "image_source": "task_image"},
        "controls_required": ["gold", "empty"],
    }


def bind_suite(conn: Conn, body: dict[str, Any], who: str) -> dict[str, Any]:
    if set(body) != BIND_KEYS:
        raise RegistryError(f"binding requires exactly {sorted(BIND_KEYS)}")
    suite, images, scorer = body["suite"], body["images"], body["scorer"]
    try:
        verify_suite(suite)
    except ImportError_ as exc:
        raise RegistryError(f"suite rejected: {exc}") from exc
    if body["expected_suite_hash"] != suite["suite_hash"]:
        raise RegistryError("expected_suite_hash does not match the supplied suite")
    if not isinstance(images, dict) or not isinstance(scorer, dict):
        raise RegistryError("images and scorer must be objects")
    if not {"id", "command"} <= set(scorer) <= {"id", "image", "command"} or not all(
        isinstance(v, str) and v for v in scorer.values()
    ):
        raise RegistryError("scorer needs non-empty id and command (and optionally image)")
    if "image" in scorer and not IMAGE_DIGEST.fullmatch(scorer["image"]):
        raise RegistryError("scorer.image must be pinned by digest")
    plans: dict[str, dict[str, Any]] = {}
    for task in suite["tasks"]:
        tid, pinned = task["task_id"], task["environment"]["image"]
        extra = images.get(tid)
        if pinned and extra and extra != pinned:
            raise RegistryError(f"task {tid}: image conflicts with the pinned importer image")
        image = pinned or extra
        if not isinstance(image, str) or not IMAGE_DIGEST.fullmatch(image):
            raise RegistryError(f"task {tid}: needs an image pinned by digest")
        if not task["scoring"]["command"] and not scorer["command"]:
            raise RegistryError(f"task {tid}: no scoring command")
        if scorer.get("image") not in (None, image):
            raise RegistryError(
                f"task {tid}: scoring runs in the task image; a different scorer.image "
                "is not executable, omit it or make it equal to the task image"
            )
        try:
            check_limits(task["limits"])
        except ValueError as exc:
            raise RegistryError(f"task {tid}: {exc}") from exc
        plans[tid] = _plan(task, image, scorer)
    if set(images) - set(plans):
        raise RegistryError(f"images name unknown tasks: {sorted(set(images) - set(plans))}")
    suite_id, version = suite["suite_id"], suite["suite_version"]
    plan_set = fingerprint({k: fingerprint(v) for k, v in sorted(plans.items())})
    row = conn.execute(
        "SELECT import_suite_hash, scorer, provenance FROM bound_suites WHERE suite_id=%s AND version=%s",
        (suite_id, version),
    ).fetchone()
    if row:
        if (
            row["import_suite_hash"] != suite["suite_hash"]
            or row["provenance"]["plan_set_hash"] != plan_set
        ):
            raise Conflict(f"{suite_id}@{version} is bound differently; publish a new version")
        return bound_view(conn, suite_id, version) | {"created": False}
    conn.execute(
        "INSERT INTO suites (suite_id, version, suite_hash, provenance, task_count)"
        " VALUES (%s,%s,%s,%s,%s)",
        (
            suite_id,
            version,
            suite["suite_hash"],
            Jsonb({**suite["provenance"], "bound": True}),
            len(plans),
        ),
    )
    conn.execute(
        "INSERT INTO bound_suites VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now())",
        (
            suite_id,
            version,
            suite["suite_hash"],
            suite["tasks_hash"],
            who,
            Jsonb(scorer),
            Jsonb({"import": suite["provenance"], "plan_set_hash": plan_set}),
            len(plans),
        ),
    )
    hidden = {t["task_id"]: t for t in suite["tasks"]}
    for tid, plan in sorted(plans.items()):
        t = hidden[tid]
        conn.execute(
            "INSERT INTO task_plans VALUES (%s,%s,%s,%s,%s)",
            (suite_id, version, tid, Jsonb(plan), fingerprint(plan)),
        )
        conn.execute(
            "INSERT INTO suite_tasks VALUES (%s,%s,%s,%s,%s)",
            (suite_id, version, tid, fingerprint(plan), dump_manifest(plan, fingerprint(plan))),
        )
        conn.execute(
            "INSERT INTO task_hidden VALUES (%s,%s,%s,%s,%s,%s)",
            (
                suite_id,
                version,
                tid,
                t["controls"].get("gold_patch"),
                t["scoring"]["test_patch"],
                Jsonb(t["scoring"]["test_files"]),
            ),
        )
    return bound_view(conn, suite_id, version) | {"created": True}


def bound_view(conn: Conn, suite_id: str, version: str | None = None) -> dict[str, Any]:
    """Plans and provenance only: gold patches, test patches and test files are never selected."""
    q = "SELECT suite_id, version, import_suite_hash, bound_by, scorer, task_count, created_at FROM bound_suites WHERE suite_id=%s"
    args: tuple[Any, ...] = (suite_id,)
    if version is not None:
        q, args = q + " AND version=%s", (suite_id, version)
    row = conn.execute(q + " ORDER BY created_at DESC LIMIT 1", args).fetchone()
    if row is None:
        raise KeyError("bound suite")
    plans = conn.execute(
        "SELECT task_id, plan, plan_hash FROM task_plans WHERE suite_id=%s AND version=%s ORDER BY task_id",
        (row["suite_id"], row["version"]),
    ).fetchall()
    row["created_at"] = row["created_at"].isoformat()
    return {
        "schema_version": 1,
        **row,
        "executable": True,
        "controls": controls_state(conn, row["suite_id"], row["version"]),
        "plans": plans,
    }


def record_controls(conn: Conn, body: dict[str, Any], who: str) -> dict[str, Any]:
    """Append a control attempt. This is ATTESTATION, not verification: the writer names a gold run
    and an empty run and we check their outcomes fit (all resolved / none resolved, full coverage,
    both finished). The submissions are not proven to be the gold patch or an empty patch, so
    ``controls_verified`` stays false until a trusted control-run path exists."""
    if set(body) != {"suite_id", "version", "gold_run_id", "empty_run_id"}:
        raise RegistryError("controls need suite_id, version, gold_run_id, empty_run_id")
    suite_id, version = body["suite_id"], body["version"]
    n = conn.execute(
        "SELECT task_count FROM suites WHERE suite_id=%s AND version=%s", (suite_id, version)
    ).fetchone()
    if n is None:
        raise KeyError("suite")
    out: dict[str, Any] = {"schema_version": 1, "suite_id": suite_id, "version": version}
    envs: dict[str, dict[str, str] | None] = {}
    for kind, key, want in (("gold", "gold_run_id", True), ("empty", "empty_run_id", False)):
        run = conn.execute(
            "SELECT r.run_id, r.suite_id, r.suite_version, a.adapter, a.config FROM runs r"
            " JOIN agents a USING (agent_id) WHERE r.run_id=%s",
            (body[key],),
        ).fetchone()
        if run is None or (run["suite_id"], run["suite_version"]) != (suite_id, version):
            raise RegistryError(f"{key} is not a run of {suite_id}@{version}")
        if run_view(conn, run["run_id"])["status"] != "completed":
            raise Conflict(f"{key} has not completed")
        rows = conn.execute(
            "SELECT t.task_id, t.status, r.resolved FROM trials t LEFT JOIN results r USING (trial_id)"
            " WHERE t.run_id=%s",
            (run["run_id"],),
        ).fetchall()
        tasks = {r["task_id"] for r in rows}
        valid = [r for r in rows if r["status"] == "completed"]
        env = run_environment(conn, run["run_id"])
        envs[kind] = env
        ok = (
            len(tasks) == n["task_count"]
            and len(valid) == len(rows)
            and all(r["resolved"] is want for r in rows)
            and env is not None
        )
        if kind == "empty" and ok and envs["gold"] != env:
            ok = False  # gold and empty must have been scored in the same effective environment
        detail = {
            "environment": env,
            "env_hash": fingerprint(env) if env else None,
            "tasks": len(tasks),
            "expected_tasks": n["task_count"],
            "resolved": sum(1 for r in rows if r["resolved"]),
            "not_completed": len(rows) - len(valid),
            "agent_adapter": run["adapter"],  # evidence of what was run, not proof of role
            "agent_config_hash": fingerprint(run["config"]),
        }
        conn.execute(
            "INSERT INTO suite_controls (suite_id, version, kind, run_id, passed, detail, attested_by)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (suite_id, version, kind, run["run_id"], ok, Jsonb(detail), who),
        )
        out[kind] = {"run_id": run["run_id"], "passed": ok, **detail}
    out.update(controls_state(conn, suite_id, version))
    return out


CONTROL_ADAPTER = {"gold": "control_gold", "empty": "control_empty"}


def controls_state(conn: Conn, suite_id: str, version: str) -> dict[str, Any]:
    """Latest qualifying evidence derived from the append-only history (old rows never change).

    ``controls_verified`` needs, per kind, a passing attempt whose run used the server-created
    control agent (adapter control_gold / control_empty). Such agents cannot be registered through
    the API and take their submission from the hidden gold patch or an empty patch, so the role is
    proven by construction rather than claimed by a writer."""
    rows = conn.execute(
        "SELECT kind, run_id, passed, detail FROM suite_controls WHERE suite_id=%s AND version=%s"
        " ORDER BY attempt_id DESC",
        (suite_id, version),
    ).fetchall()
    policy = controls_policy(conn, suite_id, version)
    seen: set[str] = set()
    latest: dict[str, str] = {}
    by_env: dict[str, dict[str, dict[str, Any]]] = {}  # env_hash -> kind -> newest attempt there
    for r in rows:
        eh = r["detail"].get("env_hash")
        if eh:  # legacy attempts without an environment can never verify
            by_env.setdefault(eh, {}).setdefault(r["kind"], r)
        if r["kind"] in seen:
            continue  # attested view: newest attempt per kind
        seen.add(r["kind"])
        if r["passed"]:
            latest[r["kind"]] = r["run_id"]
    # Verified is per effective scorer environment: within one environment the newest attempt per
    # kind decides (a later failing generation revokes it); a pass in another environment never
    # authorises this one.
    envs: list[dict[str, Any]] = []
    for eh, kinds in by_env.items():
        if set(kinds) == {"gold", "empty"} and all(
            k["passed"] and k["detail"].get("agent_adapter") == CONTROL_ADAPTER[kind]
            for kind, k in kinds.items()
        ):
            envs.append(
                {
                    "env_hash": eh,
                    "gold_run_id": kinds["gold"]["run_id"],
                    "empty_run_id": kinds["empty"]["run_id"],
                    "environment": kinds["gold"]["detail"]["environment"],
                }
            )
    verified = {"gold": envs[0]["gold_run_id"], "empty": envs[0]["empty_run_id"]} if envs else {}
    return {
        "controls_policy": policy,
        "controls_attested": set(latest) == {"gold", "empty"},
        # a waived suite has no trusted gold, so nothing can verify it
        "controls_verified": policy == "required" and bool(envs),
        "controls_evidence": latest,
        "controls_verified_evidence": verified,
        "controls_environments": envs if policy == "required" else [],
    }


def verified_pairs(conn: Conn, suite_id: str, version: str) -> set[tuple[str, str]]:
    """(task_hash, environment) pairs a verified control generation covers."""
    state = controls_state(conn, suite_id, version)
    return {(t, e) for env in state["controls_environments"] for t, e in env["environment"].items()}


def trial_environment(prov: dict[str, Any] | None) -> str | None:
    """Effective scorer identity a result row was scored under: image, resolved image id, runner."""
    if not prov or not prov.get("scorer_image"):
        return None
    return (
        f"{prov['scorer_image']}|{prov.get('scorer_image_id', '')}|{prov.get('scorer_runner_hash')}"
    )


def run_environment(conn: Conn, run_id: str) -> dict[str, str] | None:
    """task_hash -> effective scorer environment actually observed for the run's completed trials.
    None when a task was scored in more than one environment or nothing was observed."""
    out: dict[str, str] = {}
    for r in conn.execute(
        "SELECT t.task_hash, r.provenance FROM trials t JOIN results r USING (trial_id)"
        " WHERE t.run_id=%s AND t.status='completed'",
        (run_id,),
    ).fetchall():
        env = trial_environment(r["provenance"])
        if env is None or out.setdefault(r["task_hash"], env) != env:
            return None
    return out or None


def controls_policy(conn: Conn, suite_id: str, version: str) -> str:
    """'required' for bound suites and unbound imports that kept the default; 'waived' for an
    explicit waiver and for suites imported before the policy existed."""
    if conn.execute(
        "SELECT 1 FROM bound_suites WHERE suite_id=%s AND version=%s", (suite_id, version)
    ).fetchone():
        return "required"
    row = conn.execute(
        "SELECT policy FROM suite_control_policy WHERE suite_id=%s AND version=%s",
        (suite_id, version),
    ).fetchone()
    return str(row["policy"]) if row else "waived"


def _control_agent(conn: Conn, kind: str) -> str:
    row = {
        "name": f"pg-control-{kind}",
        "version": "1",
        "adapter": CONTROL_ADAPTER[kind],
        "image": "none",
        "config": {},
        "model": "none",
        "source_revision": "0" * 40,
    }
    agent_id = fingerprint(row)
    conn.execute(
        "INSERT INTO agents (agent_id, name, version, adapter, image, config, model, source_revision)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (
            agent_id,
            row["name"],
            row["version"],
            row["adapter"],
            row["image"],
            Jsonb(row["config"]),
            row["model"],
            row["source_revision"],
        ),
    )
    return agent_id


def start_control_runs(
    conn: Conn, suite_id: str, version: str, generation: str = "1"
) -> dict[str, Any]:
    """Create (idempotently) the gold and empty control runs for a suite whose policy is required."""
    if not conn.execute(
        "SELECT 1 FROM suites WHERE suite_id=%s AND version=%s", (suite_id, version)
    ).fetchone():
        raise KeyError("suite")
    if controls_policy(conn, suite_id, version) != "required":
        raise Conflict(f"{suite_id}@{version} has controls_policy 'waived': no trusted gold to run")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", generation):
        raise RegistryError("generation must match [A-Za-z0-9._-]{1,32}")
    out: dict[str, Any] = {
        "schema_version": 1,
        "suite_id": suite_id,
        "version": version,
        "generation": generation,
    }
    for kind in ("gold", "empty"):
        # Same generation = same runs (idempotent retries); a new generation after an environment
        # change creates fresh runs and never rewrites earlier evidence.
        run = create_run(
            conn,
            {
                "client_request_id": f"control-{kind}-{fingerprint([suite_id, version, generation])[:24]}",
                "agent": {"agent_id": _control_agent(conn, kind)},
                "suite": {"suite_id": suite_id, "version": version},
                "seeds": [0],
                "scorer_version": "control-v1",
                "analysis_version": "control-v1",
                "label": f"control-{kind}",
                "concurrency": 4,
            },
        )
        out[f"{kind}_run_id"] = run["run_id"]
    return out
