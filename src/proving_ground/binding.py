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

import re
from typing import Any

from psycopg.types.json import Jsonb

from proving_ground.contracts import fingerprint
from proving_ground.db import Conn
from proving_ground.importers import ImportError_, verify_suite
from proving_ground.registry import Conflict, RegistryError, run_view

IMAGE_DIGEST = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64}$")
BIND_KEYS = {"suite", "expected_suite_hash", "images", "scorer"}


def evaluate_cases(
    fail_to_pass: list[str], pass_to_pass: list[str], cases: list[dict[str, str]]
) -> dict[str, Any]:
    """Enforce the case sets. Resolved only if every F2P and every P2P case is present and
    passed; missing, skipped, errored or failed required cases are never success."""
    status = {c["name"]: c["status"] for c in cases}
    required = [*fail_to_pass, *pass_to_pass]
    missing = sorted(n for n in required if n not in status)
    bad = sorted(n for n in required if n in status and status[n] != "passed")
    return {
        "resolved": bool(fail_to_pass) and not missing and not bad,
        "missing": missing,
        "not_passed": bad,
        "f2p_total": len(fail_to_pass),
        "p2p_total": len(pass_to_pass),
    }


def _plan(task: dict[str, Any], image: str, scorer: dict[str, Any]) -> dict[str, Any]:
    sc, env = task["scoring"], task["environment"]
    command = sc["command"] or scorer["command"]
    if not sc["fail_to_pass"]:
        raise RegistryError(f"task {task['task_id']}: fail_to_pass must be non-empty")
    return {
        "task_id": task["task_id"],
        "repo": task["repo"],
        "base_commit": task["base_commit"],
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
        "scorer": {"id": scorer["id"], "image": scorer["image"]},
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
    if set(scorer) != {"id", "image", "command"} or not all(
        isinstance(v, str) and v for v in scorer.values()
    ):
        raise RegistryError("scorer needs exactly non-empty id, image and command")
    if not IMAGE_DIGEST.fullmatch(scorer["image"]):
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
        "executable": False,
        "executable_reason": "bound-task execution engine is not implemented in this release",
        "plans": plans,
    }


def record_controls(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    """Attest an executable suite version: a gold-patch run must resolve every task and an
    empty-submission run must resolve none. Both runs must be finished and cover the suite."""
    if set(body) != {"suite_id", "version", "gold_run_id", "empty_run_id"}:
        raise RegistryError("controls need suite_id, version, gold_run_id, empty_run_id")
    suite_id, version = body["suite_id"], body["version"]
    n = conn.execute(
        "SELECT task_count FROM suites WHERE suite_id=%s AND version=%s", (suite_id, version)
    ).fetchone()
    if n is None:
        raise KeyError("suite")
    out: dict[str, Any] = {"schema_version": 1, "suite_id": suite_id, "version": version}
    for kind, key, want in (("gold", "gold_run_id", True), ("empty", "empty_run_id", False)):
        run = conn.execute(
            "SELECT run_id, suite_id, suite_version FROM runs WHERE run_id=%s", (body[key],)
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
        ok = (
            len(tasks) == n["task_count"]
            and len(valid) == len(rows)
            and all(r["resolved"] is want for r in rows)
        )
        detail = {
            "tasks": len(tasks),
            "expected_tasks": n["task_count"],
            "resolved": sum(1 for r in rows if r["resolved"]),
            "not_completed": len(rows) - len(valid),
        }
        conn.execute(
            "INSERT INTO suite_controls (suite_id, version, kind, run_id, passed, detail)"
            " VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (suite_id, version, kind, run["run_id"], ok, Jsonb(detail)),
        )
        stored = conn.execute(  # first attestation wins: controls are immutable per suite version
            "SELECT run_id, passed, detail FROM suite_controls WHERE suite_id=%s AND version=%s AND kind=%s",
            (suite_id, version, kind),
        ).fetchone()
        assert stored is not None
        out[kind] = {"run_id": stored["run_id"], "passed": stored["passed"], **stored["detail"]}
    out["controls_passed"] = controls_passed(conn, suite_id, version)
    return out


def controls_passed(conn: Conn, suite_id: str, version: str) -> bool:
    rows = conn.execute(
        "SELECT kind, passed FROM suite_controls WHERE suite_id=%s AND version=%s",
        (suite_id, version),
    ).fetchall()
    return {r["kind"] for r in rows if r["passed"]} == {"gold", "empty"}
