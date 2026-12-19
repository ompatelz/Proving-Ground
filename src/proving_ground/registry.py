"""Immutable suite/agent/run registration. All validation of untrusted API input lives here."""

import json
import re
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from proving_ground.contracts import Submission, fingerprint
from proving_ground.db import Conn, emit
from proving_ground.manifests import dump_task, loads_task

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ADAPTERS = ("mock", "naive", "anvil")
MAX_TASKS = 500
MAX_TRIALS = 5000
# Server-side ceilings: a client may lower a limit but never exceed these.
LIMIT_CEILINGS = {"memory_mb": 1024, "cpus": 2.0, "pids": 256}
LIMIT_FLOORS = {"memory_mb": 64, "cpus": 0.1, "pids": 8}  # below this Docker/python cannot start
DEFAULT_LIMITS = {"memory_mb": 256, "cpus": 1.0, "pids": 64}


class RegistryError(ValueError):
    """Invalid input (HTTP 422)."""


class Conflict(RuntimeError):
    """Identity already registered with different content (HTTP 409)."""


def _ident(value: Any, name: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise RegistryError(f"{name} must match {ID_RE.pattern}")
    return value


def import_suite(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    required_keys = {"suite_id", "version", "source", "tasks"}
    allowed = required_keys | {"controls_policy", "controls"}
    if set(body) - allowed or not required_keys <= set(body):
        raise RegistryError(
            f"suite import requires {sorted(required_keys)}, optional {sorted(allowed - required_keys)}"
        )
    policy = body.get("controls_policy", "required")
    if policy not in ("required", "waived"):
        raise RegistryError("controls_policy must be 'required' or 'waived'")
    suite_id, version = _ident(body["suite_id"], "suite_id"), _ident(body["version"], "version")
    source = body["source"]
    required = {"kind", "name", "acquired_on", "terms_review", "selection", "exclusions"}
    if not isinstance(source, dict) or not required <= set(source):
        raise RegistryError(f"source provenance requires {sorted(required)}")
    if source["kind"] not in ("inline-manifests", "synthetic"):
        # Host paths and URLs are deliberately unsupported: the API process never fetches or runs
        # task setup; reviewed public importers are a later, separately reviewed slice.
        raise RegistryError("source.kind must be 'inline-manifests' or 'synthetic'")
    raw_tasks = body["tasks"]
    if not isinstance(raw_tasks, list) or not 0 < len(raw_tasks) <= MAX_TASKS:
        raise RegistryError(f"tasks must be a list of 1..{MAX_TASKS} manifests")
    tasks = {}
    for manifest in raw_tasks:
        try:
            task = loads_task(json.dumps(manifest))
        except (ValueError, TypeError) as exc:
            raise RegistryError(f"invalid task manifest: {exc}") from exc
        if task.suite_version != version:
            raise RegistryError(f"task {task.task_id} suite_version must equal {version}")
        if task.task_id in tasks:
            raise RegistryError(f"duplicate task_id {task.task_id}")
        tasks[task.task_id] = task
    gold = _gold_material(body.get("controls"), tasks, policy)
    suite_hash = fingerprint({k: t.digest for k, t in sorted(tasks.items())})
    row = conn.execute(
        "SELECT suite_hash, provenance FROM suites WHERE suite_id=%s AND version=%s",
        (suite_id, version),
    ).fetchone()
    if row:
        if row["suite_hash"] != suite_hash:
            raise Conflict(
                f"{suite_id}@{version} exists with different tasks; publish a new version"
            )
        stored = _stored_policy(conn, suite_id, version)
        if stored is not None and (stored["policy"], stored["gold"]) != (policy, gold):
            raise Conflict(f"{suite_id}@{version} exists with a different controls policy or gold")
        return suite_view(conn, suite_id, version) | {"created": False}
    conn.execute(
        "INSERT INTO suites (suite_id, version, suite_hash, provenance, task_count)"
        " VALUES (%s, %s, %s, %s, %s)",
        (suite_id, version, suite_hash, Jsonb(source), len(tasks)),
    )
    for task_id, task in sorted(tasks.items()):
        conn.execute(
            "INSERT INTO suite_tasks VALUES (%s, %s, %s, %s, %s)",
            (suite_id, version, task_id, task.digest, dump_task(task)),
        )
    conn.execute(
        "INSERT INTO suite_control_policy (suite_id, version, policy, set_by) VALUES (%s,%s,%s,%s)",
        (suite_id, version, policy, "import"),
    )
    for task_id, reps in sorted(gold.items()):
        conn.execute(
            "INSERT INTO suite_control_gold VALUES (%s,%s,%s,%s)",
            (suite_id, version, task_id, Jsonb(reps)),
        )
    return suite_view(conn, suite_id, version) | {"created": True}


def _gold_material(controls: Any, tasks: dict[str, Any], policy: str) -> dict[str, list[list[str]]]:
    """Validated gold replacements per task. ``required`` needs gold for every task so the server
    can run the gold control itself; ``waived`` takes none (it can never yield verified controls)."""
    if policy == "waived":
        if controls:
            raise RegistryError("controls are only accepted with controls_policy 'required'")
        return {}
    gold = (
        controls.get("gold") if isinstance(controls, dict) and set(controls) == {"gold"} else None
    )
    if not isinstance(gold, dict) or set(gold) != set(tasks):
        raise RegistryError(
            "controls_policy 'required' needs controls {'gold': {task_id: [[path, content], ...]}}"
            " for every task (or pass controls_policy 'waived' explicitly)"
        )
    out: dict[str, list[list[str]]] = {}
    for task_id, reps in sorted(gold.items()):
        try:
            pairs = tuple((p, c) for p, c in reps)
            if not pairs or not all(isinstance(x, str) for pc in pairs for x in pc):
                raise ValueError("gold needs at least one [path, content] string pair")
            Submission(pairs).apply(tasks[task_id])
        except (ValueError, TypeError) as exc:
            raise RegistryError(f"invalid gold for {task_id}: {exc}") from exc
        out[task_id] = [[p, c] for p, c in pairs]
    return out


def _stored_policy(conn: Conn, suite_id: str, version: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT policy FROM suite_control_policy WHERE suite_id=%s AND version=%s",
        (suite_id, version),
    ).fetchone()
    if row is None:
        return None  # legacy suite imported before the policy existed
    gold = {
        r["task_id"]: r["replacements"]
        for r in conn.execute(
            "SELECT task_id, replacements FROM suite_control_gold WHERE suite_id=%s AND version=%s",
            (suite_id, version),
        ).fetchall()
    }
    return {"policy": row["policy"], "gold": gold}


def suite_view(conn: Conn, suite_id: str, version: str | None = None) -> dict[str, Any]:
    if version is None:
        row = conn.execute(
            "SELECT * FROM suites WHERE suite_id=%s ORDER BY created_at DESC LIMIT 1", (suite_id,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM suites WHERE suite_id=%s AND version=%s", (suite_id, version)
        ).fetchone()
    if row is None:
        raise KeyError("suite")
    tasks = conn.execute(
        "SELECT task_id, task_hash FROM suite_tasks WHERE suite_id=%s AND version=%s ORDER BY task_id",
        (row["suite_id"], row["version"]),
    ).fetchall()
    return {
        "schema_version": 1,
        "suite_id": row["suite_id"],
        "version": row["version"],
        "suite_hash": row["suite_hash"],
        "task_count": row["task_count"],
        "provenance": row["provenance"],
        **_controls_state(conn, row["suite_id"], row["version"]),
        "tasks": tasks,
        "created_at": row["created_at"].isoformat(),
    }


def register_agent(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    fields = {"name", "version", "adapter", "image", "config", "model", "source_revision"}
    if set(body) != fields:
        raise RegistryError(f"agent registration requires exactly {sorted(fields)}")
    name, version = _ident(body["name"], "name"), _ident(body["version"], "version")
    if body["adapter"] not in ADAPTERS:
        raise RegistryError(f"adapter must be one of {ADAPTERS}")
    for key in ("image", "model", "source_revision"):
        if not isinstance(body[key], str) or not body[key].strip() or len(body[key]) > 300:
            raise RegistryError(f"{key} must be a nonempty string")
    if body["image"].startswith("-"):
        raise RegistryError("image must not start with '-'")
    config = body["config"]
    if not isinstance(config, dict) or len(str(config)) > 200_000:
        raise RegistryError("config must be an object under 200 KB")
    command = config.get("command")
    if (
        body["adapter"] == "anvil"
        and command is not None
        and (
            not isinstance(command, list)
            or not command
            or not all(isinstance(c, str) for c in command)
        )
    ):
        raise RegistryError("anvil config.command must be a nonempty list of strings")
    agent_id = fingerprint({k: body[k] for k in sorted(fields)})
    row = conn.execute(
        "SELECT agent_id FROM agents WHERE name=%s AND version=%s", (name, version)
    ).fetchone()
    if row:
        if row["agent_id"] != agent_id:
            raise Conflict(f"agent {name}@{version} exists with different content")
        return agent_view(conn, agent_id) | {"created": False}
    conn.execute(
        "INSERT INTO agents (agent_id, name, version, adapter, image, config, model, source_revision)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            agent_id,
            name,
            version,
            body["adapter"],
            body["image"],
            Jsonb(config),
            body["model"],
            body["source_revision"],
        ),
    )
    return agent_view(conn, agent_id) | {"created": True}


def list_suites(conn: Conn, limit: int, offset: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT suite_id, version, suite_hash, task_count, created_at FROM suites"
        " ORDER BY created_at DESC, suite_id, version LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    for r in rows:
        r["created_at"] = r["created_at"].isoformat()
    return rows


def list_agents(conn: Conn, limit: int, offset: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT agent_id, name, version, adapter, model, created_at FROM agents"
        " ORDER BY created_at DESC, agent_id LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    for r in rows:
        r["created_at"] = r["created_at"].isoformat()
    return rows


def agent_view(conn: Conn, agent_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM agents WHERE agent_id=%s", (agent_id,)).fetchone()
    if row is None:
        raise KeyError("agent")
    row["created_at"] = row["created_at"].isoformat()
    return {"schema_version": 1, **row}


HEX64 = re.compile(r"^[0-9a-f]{64}$")
BUDGET_KEYS = {
    "per_trial_usd": (0.1, 50),
    "per_run_usd": (1.0, 500),
    "agent_timeout_s": (120, 3600),
    "score_timeout_s": (30, 600),
    "per_trial_tokens": (20_000, 5_000_000),
}


def _number(body: dict[str, Any], key: str, default: float, ceiling: float) -> float:
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= ceiling:
        raise RegistryError(f"{key} must be a number in (0, {ceiling}]")
    return float(value)


def _int(body: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    value = body.get(key, default)
    if type(value) is not int or not lo <= value <= hi:
        raise RegistryError(f"{key} must be an integer in [{lo}, {hi}]")
    return value


def _resolve_agent(conn: Conn, agent: Any) -> str:
    if not isinstance(agent, dict):
        raise RegistryError("agent must be an object")
    if set(agent) == {"agent_id"}:
        if (
            conn.execute("SELECT 1 FROM agents WHERE agent_id=%s", (agent["agent_id"],)).fetchone()
            is None
        ):
            raise RegistryError("unknown agent_id")
        return str(agent["agent_id"])
    extra = set(agent) - {
        "name",
        "version",
        "git_sha",
        "config",
        "image",
        "image_digest",
        "adapter",
        "model",
    }
    if extra or "name" not in agent:
        raise RegistryError(
            "agent takes name, git_sha, config, image|image_digest, adapter, model, version"
        )
    config = agent.get("config", {})
    sha = agent.get("git_sha", "unspecified")
    image = agent.get("image") or agent.get("image_digest") or "python:3.12-slim"
    return str(
        register_agent(
            conn,
            {
                "name": agent["name"],
                "version": agent.get("version") or sha[:12] or "unspecified",
                "adapter": agent.get("adapter", "anvil"),
                "image": image,
                "config": config,
                "model": agent.get("model")
                or (config.get("model") if isinstance(config, dict) else None)
                or "unspecified",
                "source_revision": sha,
            },
        )["agent_id"]
    )


def create_run(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "client_request_id",
        "cache_identity",
        "reuse_completed",
        "agent",
        "suite",
        "task_hashes",
        "task_ids",
        "seeds",
        "budgets",
        "scorer_version",
        "analysis_version",
        "label",
        "concurrency",
        "max_attempts",
        "limits",
        "scorer_reruns",
        "schema_version",
    }
    required = {
        "client_request_id",
        "agent",
        "suite",
        "seeds",
        "scorer_version",
        "analysis_version",
    }
    if set(body) - allowed or not required <= set(body):
        raise RegistryError(
            f"run fields must be within {sorted(allowed)}; required {sorted(required)}"
        )
    if body.get("schema_version", 1) != 1:
        raise RegistryError("unsupported schema_version")
    request_id = _ident(body["client_request_id"], "client_request_id")
    request_hash = fingerprint(body)
    existing = conn.execute(
        "SELECT run_id, request_hash FROM runs WHERE request_id=%s", (request_id,)
    ).fetchone()
    if existing:
        if existing["request_hash"] != request_hash:
            raise Conflict("client_request_id was already used with a different run definition")
        return run_view(conn, existing["run_id"]) | {"created": False, "reused": False}
    for key in ("scorer_version", "analysis_version"):
        if not isinstance(body[key], str) or not body[key].strip() or len(body[key]) > 100:
            raise RegistryError(f"{key} must be a nonempty string")
    cache_identity = body.get("cache_identity")
    if cache_identity is not None and not (
        isinstance(cache_identity, str) and HEX64.match(cache_identity)
    ):
        raise RegistryError("cache_identity must be 64 lowercase hex characters")
    reuse = body.get("reuse_completed", False)
    if type(reuse) is not bool or (reuse and not cache_identity):
        raise RegistryError("reuse_completed must be a boolean and needs cache_identity")
    seeds = body["seeds"]
    if (
        not isinstance(seeds, list)
        or not seeds
        or len(seeds) > 100
        or not all(type(s) is int and 0 <= s < 2**31 for s in seeds)
        or len(set(seeds)) != len(seeds)
    ):
        raise RegistryError("seeds must be 1..100 unique nonnegative integers")
    raw_budgets, limits = body.get("budgets", {}), {**DEFAULT_LIMITS, **body.get("limits", {})}
    if not isinstance(raw_budgets, dict) or set(raw_budgets) - set(BUDGET_KEYS):
        raise RegistryError(f"budgets accepts {sorted(BUDGET_KEYS)}")
    if set(limits) != set(DEFAULT_LIMITS):
        raise RegistryError("limits accepts memory_mb, cpus, pids")
    for key, ceiling in LIMIT_CEILINGS.items():
        floor = LIMIT_FLOORS[key]
        if (
            not isinstance(limits[key], int | float)
            or isinstance(limits[key], bool)
            or not floor <= limits[key] <= ceiling
        ):
            raise RegistryError(f"limits.{key} must be in [{floor}, {ceiling}]")
    if limits["memory_mb"] != int(limits["memory_mb"]) or limits["pids"] != int(limits["pids"]):
        raise RegistryError("limits.memory_mb and limits.pids must be whole numbers")
    budgets = {k: _number(raw_budgets, k, *d) for k, d in BUDGET_KEYS.items()}
    max_attempts = _int(body, "max_attempts", 3, 1, 10)
    scorer_reruns = _int(body, "scorer_reruns", 0, 0, 3)  # extra scoring passes per trial, bounded
    concurrency = _int(body, "concurrency", 2, 1, 64)
    suite_ref = body["suite"]
    if not isinstance(suite_ref, dict) or not {"suite_id", "version"} <= set(suite_ref) <= {
        "suite_id",
        "version",
        "hash",
    }:
        raise RegistryError("suite needs suite_id, version and optionally hash")
    suite = conn.execute(
        "SELECT suite_hash FROM suites WHERE suite_id=%s AND version=%s",
        (suite_ref["suite_id"], suite_ref["version"]),
    ).fetchone()
    if suite is None:
        raise RegistryError("unknown suite version")
    if suite_ref.get("hash") not in (None, suite["suite_hash"]):
        raise RegistryError("suite.hash does not match the registered suite")
    rows = conn.execute(
        "SELECT task_id, task_hash, manifest FROM suite_tasks WHERE suite_id=%s AND version=%s ORDER BY task_id",
        (suite_ref["suite_id"], suite_ref["version"]),
    ).fetchall()
    for key, column in (("task_ids", "task_id"), ("task_hashes", "task_hash")):
        wanted = body.get(key)
        if wanted is not None:
            if (
                not isinstance(wanted, list)
                or not wanted
                or not set(wanted) <= {r[column] for r in rows}
            ):
                raise RegistryError(f"{key} must be a nonempty subset of the suite's tasks")
            rows = [r for r in rows if r[column] in set(wanted)]
    if len(rows) * len(seeds) > MAX_TRIALS:
        raise RegistryError(f"run would exceed {MAX_TRIALS} trials")
    agent_id = _resolve_agent(conn, body["agent"])
    _require_verified_controls(conn, suite_ref["suite_id"], suite_ref["version"], agent_id)
    definition = {
        "agent": agent_id,
        "suite": suite["suite_hash"],
        "tasks": sorted(r["task_hash"] for r in rows),
        "seeds": sorted(seeds),
        "budgets": budgets,
        "limits": limits,
        "max_attempts": max_attempts,
        "scorer_version": body["scorer_version"],
        "analysis_version": body["analysis_version"],
    }
    if scorer_reruns:  # only when asked, so existing run definitions keep their hash
        definition["scorer_reruns"] = scorer_reruns
    definition_hash = fingerprint(definition)
    if reuse:
        for cand in conn.execute(
            "SELECT run_id FROM runs WHERE cache_identity=%s AND definition_hash=%s"
            " ORDER BY created_at DESC",
            (cache_identity, definition_hash),
        ).fetchall():
            view = run_view(conn, cand["run_id"])
            if (
                view["status"] == "completed"
            ):  # infra-failed, cancelled or unfinished runs are never reused
                return view | {"created": False, "reused": True}
    run_id = uuid.uuid4().hex
    spec = {
        "seeds": seeds,
        "task_ids": [r["task_id"] for r in rows],
        "limits": limits,
        "budgets": budgets,
        "scorer_version": body["scorer_version"],
        "analysis_version": body["analysis_version"],
    }
    if scorer_reruns:
        spec["scorer_reruns"] = scorer_reruns
    agent_row = agent_view(conn, agent_id)
    label = body.get("label") or f"{agent_row['name']}@{agent_row['version']}"
    conn.execute(
        "INSERT INTO runs (run_id, request_id, request_hash, label, cache_identity, definition_hash, agent_id,"
        " suite_id, suite_version, spec, concurrency, timeout_s, max_attempts, run_cost_cap_micro)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            run_id,
            request_id,
            request_hash,
            str(label)[:200],
            cache_identity,
            definition_hash,
            agent_id,
            suite_ref["suite_id"],
            suite_ref["version"],
            Jsonb(spec),
            concurrency,
            int(budgets["agent_timeout_s"]),
            max_attempts,
            round(budgets["per_run_usd"] * 1_000_000),
        ),
    )
    for row in rows:
        for seed in seeds:
            # Same formula as contracts.trial_id; task_hash is the task digest or a bound plan hash.
            identity = fingerprint({"task": row["task_hash"], "agent": agent_id, "seed": seed})
            pid = fingerprint({"run": run_id, "identity": identity})
            conn.execute(
                "INSERT INTO trials (trial_id, identity, run_id, task_id, task_hash, seed)"
                " VALUES (%s,%s,%s,%s,%s,%s)",
                (pid, identity, run_id, row["task_id"], row["task_hash"], seed),
            )
            conn.execute(
                "INSERT INTO trial_budgets (trial_id, token_cap, cost_cap_micro) VALUES (%s,%s,%s)",
                (
                    pid,
                    int(budgets["per_trial_tokens"]),
                    round(budgets["per_trial_usd"] * 1_000_000),
                ),
            )
    emit(conn, run_id, None, "run_created", trials=len(rows) * len(seeds))
    return run_view(conn, run_id) | {"created": True, "reused": False}


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def run_view(conn: Conn, run_id: str) -> dict[str, Any]:
    """Dashboard/action run shape (schema_version 1). Money is USD, fractions are 0..1."""
    run = conn.execute(
        "SELECT r.*, s.suite_hash, s.provenance, s.task_count FROM runs r JOIN suites s"
        " ON s.suite_id=r.suite_id AND s.version=r.suite_version WHERE r.run_id=%s",
        (run_id,),
    ).fetchone()
    if run is None:
        raise KeyError("run")
    counts = {
        r["status"]: r["n"]
        for r in conn.execute(
            "SELECT status, count(*) AS n FROM trials WHERE run_id=%s GROUP BY status", (run_id,)
        )
    }
    total = sum(counts.values())
    active = counts.get("queued", 0) + counts.get("running", 0)
    failed = counts.get("infra_error", 0) + counts.get("scorer_error", 0)
    if active:
        status = (
            "cancelling"
            if run["cancel_requested"]
            else ("running" if counts.get("running") else "queued")
        )
        status = "running" if status == "cancelling" else status
    elif counts.get("cancelled"):
        status = "cancelled"
    elif failed:
        status = "failed"
    else:
        status = "completed"
    agent = conn.execute(
        "SELECT name, version, model, source_revision FROM agents WHERE agent_id=%s",
        (run["agent_id"],),
    ).fetchone()
    stats = conn.execute(
        "SELECT count(*) FILTER (WHERE t.status IN ('completed','agent_timeout','agent_budget_exceeded','agent_error'))"
        " AS n, count(*) FILTER (WHERE r.resolved) AS resolved,"
        " coalesce(sum(r.cost_micro) FILTER (WHERE t.status IN ('completed','agent_timeout',"
        "'agent_budget_exceeded','agent_error')),0)::bigint AS cost,"
        " coalesce(sum(r.tokens_in+r.tokens_out),0)::bigint AS tokens,"
        " coalesce(sum(greatest(t.attempt_count-1,0)),0)::bigint AS retries FROM trials t"
        " LEFT JOIN results r USING (trial_id) WHERE t.run_id=%s",
        (run_id,),
    ).fetchone()
    assert stats is not None and agent is not None
    n, resolved = int(stats["n"]), int(stats["resolved"])
    low, high = wilson(resolved, n)
    prov = run["provenance"]
    return {
        "schema_version": 1,
        "run_id": run_id,
        "label": run["label"],
        "status": status,
        "cancel_requested": run["cancel_requested"],
        "created_at": run["created_at"].isoformat(),
        "request_id": run["request_id"],
        "cache_identity": run["cache_identity"],
        "synthetic": prov.get("kind") == "synthetic",
        "agent": {
            "agent_id": run["agent_id"],
            "name": agent["name"],
            "version": agent["version"],
            "model": agent["model"],
            "git_sha": agent["source_revision"],
        },
        "suite": {
            "suite_id": run["suite_id"],
            "version": run["suite_version"],
            "hash": run["suite_hash"],
            "task_count": run["task_count"],
            "provenance": {
                "source": prov.get("name"),
                "acquired_on": prov.get("acquired_on"),
                "terms_review": prov.get("terms_review"),
                "exclusion_rationale": prov.get("exclusions"),
            },
        },
        "seeds": run["spec"]["seeds"],
        "analysis_version": run["spec"]["analysis_version"],
        "scorer_version": run["spec"]["scorer_version"],
        "spec": run["spec"],
        "concurrency": run["concurrency"],
        "max_attempts": run["max_attempts"],
        "progress": {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "completed": total - active - failed - counts.get("cancelled", 0),
            "failed": failed,
            "cancelled": counts.get("cancelled", 0),
            "total": total,
        },
        "summary": {
            "n_trials": n,
            "resolved": resolved,
            "rate": resolved / n if n else None,
            "rate_low": low if n else None,
            "rate_high": high if n else None,
            "interval_method": "wilson",
            "level": 0.95,
            "cost_per_trial_usd": stats["cost"] / 1e6 / n if n else None,
            "cost_per_resolved_usd": stats["cost"] / 1e6 / resolved if resolved else None,
            "infra_failures": failed,
            "agent_failures": n - resolved,
            "retries": int(stats["retries"]),
            "tokens": int(stats["tokens"]),
            "spent_usd": run["spent_micro"] / 1e6,
            "reserved_usd": run["reserved_micro"] / 1e6,
            "run_cost_cap_usd": run["run_cost_cap_micro"] / 1e6,
        },
    }


def _controls_state(conn: Conn, suite_id: str, version: str) -> dict[str, Any]:
    from proving_ground.binding import controls_state  # binding imports this module

    return controls_state(conn, suite_id, version)


def _require_verified_controls(conn: Conn, suite_id: str, version: str, agent_id: str) -> None:
    """Suites whose controls policy is 'required' (all bound suites, new unbound imports by
    default) only accept real agents once the trusted gold/empty control runs have passed."""
    from proving_ground.binding import controls_state

    if controls_state(conn, suite_id, version)["controls_policy"] != "required":
        return
    adapter = conn.execute("SELECT adapter FROM agents WHERE agent_id=%s", (agent_id,)).fetchone()
    if adapter and adapter["adapter"].startswith("control_"):
        return
    if not controls_state(conn, suite_id, version)["controls_verified"]:
        raise Conflict(
            f"{suite_id}@{version} has no verified gold/empty controls; run POST "
            f"/v1/suites/{suite_id}/controls/run then POST /v1/suites/controls"
        )
