"""Read models in the dashboard/action contract shape (schema_version 1)."""

import difflib
import json
from typing import Any

from proving_ground import bound_exec
from proving_ground.binding import parse_manifest
from proving_ground.db import Conn
from proving_ground.manifests import loads_task
from proving_ground.registry import run_view

AGENT_SIDE = ("completed", "agent_timeout", "agent_budget_exceeded", "agent_error")


def ui_status(status: str) -> str:
    """Dashboard vocabulary; the precise platform status is carried as ``outcome``."""
    return {
        "queued": "queued",
        "running": "running",
        "infra_error": "infra_failed",
        "scorer_error": "infra_failed",
        "cancelled": "cancelled",
    }.get(status, "scored")


def failure_tags(status: str, resolved: bool | None) -> list[dict[str, Any]]:
    tag = {
        "agent_timeout": "timeout",
        "agent_budget_exceeded": "budget_exhausted",
        "agent_error": "agent_crash_or_invalid_output",
    }.get(status)
    if tag is None and status == "completed" and resolved is False:
        tag = "tests_failed"
    if tag is None:
        return []
    return [
        {
            "tag": tag,
            "source": "heuristic",
            "classifier_version": "platform-status-v1",
            "calibrated": False,
        }
    ]


def _analysis_tags(status: str, resolved: bool | None) -> dict[str, Any] | None:
    """Rule-based hypotheses from proving_ground.analysis; platform traces carry no tool-call
    events yet, so only status-derived tags can fire (they are not calibrated judgments)."""
    if status not in AGENT_SIDE:
        return None
    try:
        from proving_ground.analysis import tag_trajectory
    except ImportError:
        return None
    return tag_trajectory({"status": status, "resolved": resolved, "events": []})


def list_runs(conn: Conn, limit: int, offset: int) -> list[dict[str, Any]]:
    ids = conn.execute(
        "SELECT run_id FROM runs ORDER BY created_at DESC, run_id LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    return [run_view(conn, r["run_id"]) for r in ids]


def trial_rows(conn: Conn, run_id: str, limit: int, offset: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.trial_id, t.task_id, t.seed, t.status, t.attempt_count, r.resolved, r.cost_micro, r.duration_ms"
        " FROM trials t LEFT JOIN results r USING (trial_id) WHERE t.run_id=%s"
        " ORDER BY t.task_id, t.seed LIMIT %s OFFSET %s",
        (run_id, limit, offset),
    ).fetchall()
    return [
        {
            "trial_id": r["trial_id"],
            "task_id": r["task_id"],
            "seed": r["seed"],
            "status": ui_status(r["status"]),
            "outcome": r["status"],
            "resolved": r["resolved"],
            "cost_usd": (r["cost_micro"] or 0) / 1e6,
            "wall_s": (r["duration_ms"] or 0) / 1000,
            "failure_tags": failure_tags(r["status"], r["resolved"]),
            "attempts": r["attempt_count"],
        }
        for r in rows
    ]


def _diff(original: dict[str, str], reps: list[list[str]]) -> dict[str, Any]:
    files, chunks = [], []
    for path, new in reps:
        old = original.get(path, "")
        lines = list(
            difflib.unified_diff(
                old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm=""
            )
        )
        files.append(
            {
                "path": path,
                "added": sum(1 for x in lines if x.startswith("+") and not x.startswith("+++")),
                "removed": sum(1 for x in lines if x.startswith("-") and not x.startswith("---")),
            }
        )
        chunks.append("\n".join(lines))
    return {"files": files, "diff": "\n".join(chunks)}


def trial_detail(conn: Conn, trial_id: str) -> dict[str, Any]:
    t = conn.execute(
        "SELECT t.*, r.suite_id, r.suite_version FROM trials t JOIN runs r USING (run_id)"
        " WHERE t.trial_id=%s",
        (trial_id,),
    ).fetchone()
    if t is None:
        raise KeyError("trial")
    attempts = conn.execute(
        "SELECT attempt_no AS n, status, detail FROM attempts WHERE trial_id=%s ORDER BY attempt_no",
        (trial_id,),
    ).fetchall()
    res = conn.execute("SELECT * FROM results WHERE trial_id=%s", (trial_id,)).fetchone()
    arts = {
        a["kind"]: a
        for a in conn.execute(
            "SELECT kind, size, sha256, attempt_no, state, content FROM artifacts WHERE trial_id=%s ORDER BY attempt_no",
            (trial_id,),
        ).fetchall()
    }  # later attempts overwrite earlier ones; the result's attempt is last
    manifest = conn.execute(
        "SELECT manifest FROM suite_tasks WHERE suite_id=%s AND version=%s AND task_id=%s",
        (t["suite_id"], t["suite_version"], t["task_id"]),
    ).fetchone()
    bound = parse_manifest(manifest["manifest"]) if manifest else None
    original = dict(loads_task(manifest["manifest"]).files) if manifest and bound is None else {}
    patch: dict[str, Any] = {"files": [], "diff": ""}
    if "patch" in arts and arts["patch"]["content"] is not None:  # NULL = quota-dropped/pruned
        reps = json.loads(bytes(arts["patch"]["content"]))
        if bound is None:
            patch = _diff(original, reps)
        else:  # the original repo files are not retained, so no honest diff can be shown
            patch = {
                "files": [{"path": p, "added": 0, "removed": 0} for p, _ in reps],
                "diff": "(full-file replacements; original repository files are not retained)",
            }
    calls = conn.execute(
        "SELECT actual_micro, tokens_in, tokens_out FROM proxy_calls WHERE trial_id=%s AND"
        " status IN ('settled','charged_unsettled') ORDER BY created_at",
        (trial_id,),
    ).fetchall()
    trajectory, cumulative, k = [], 0.0, 0
    if "trace" in arts and arts["trace"]["content"] is not None:
        for step, event in enumerate(json.loads(bytes(arts["trace"]["content"])), 1):
            cost = tin = tout = 0
            if event["kind"] == "llm" and k < len(calls):
                cost, tin, tout = (
                    calls[k]["actual_micro"] / 1e6,
                    calls[k]["tokens_in"],
                    calls[k]["tokens_out"],
                )
                k += 1
            cumulative += cost
            trajectory.append(
                {
                    "step": step,
                    "kind": "model_call" if event["kind"] == "llm" else event["kind"],
                    "tool": None,
                    "summary": event["summary"],
                    "content": event["summary"],
                    "cost_usd": cost,
                    "cumulative_cost_usd": cumulative,
                    "tokens_in": tin,
                    "tokens_out": tout,
                    "redactions": event["summary"].count("[REDACTED]"),
                }
            )
    prov = res["provenance"] if res else {}
    return {
        "schema_version": 1,
        "trial_id": trial_id,
        "run_id": t["run_id"],
        "task_id": t["task_id"],
        "seed": t["seed"],
        "identity": t["identity"],
        "status": ui_status(t["status"]),
        "outcome": t["status"],
        "resolved": res["resolved"] if res else None,
        "attempts": attempts,
        "scorer": {
            "version": prov.get("scorer_runner_hash", "")[:16],
            "command": "trusted runner: python -m unittest",
            "image": prov.get("scorer_image"),
            "detail": res["detail"] if res else "",
            "cases": [
                {"name": c["name"], "outcome": c["status"]} for c in (res["cases"] if res else [])
            ],
        },
        "trajectory": trajectory,
        "failure_tags": failure_tags(t["status"], res["resolved"] if res else None),
        "analysis_tags": _analysis_tags(t["status"], res["resolved"] if res else None),
        "patch": patch,
        "provenance": prov,
        "artifacts": [
            {
                "artifact_id": k,
                "kind": k,
                "size_bytes": a["size"],
                "sha256": a["sha256"],
                "state": a["state"],
                "available": a["content"] is not None,
            }
            for k, a in sorted(arts.items())
        ],
        "cost_usd": (res["cost_micro"] / 1e6) if res else 0.0,
    }


def _result_records(conn: Conn, run_id: str) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT t.task_id, t.task_hash, t.seed, t.identity, t.trial_id, t.status, t.attempt_count, r.resolved,"
        " r.cost_micro, r.tokens_in, r.tokens_out, r.duration_ms, r.detail, r.provenance FROM trials t"
        " LEFT JOIN results r USING (trial_id) WHERE t.run_id=%s ORDER BY t.task_id, t.seed",
        (run_id,),
    ).fetchall()


def _bound_envs(conn: Conn, run_id: str) -> dict[str, str]:
    """task_id -> scorer environment a bound task would be scored in (its own task image)."""
    out = {}
    for r in conn.execute(
        "SELECT st.task_id, st.manifest FROM suite_tasks st JOIN runs r"
        " ON r.suite_id=st.suite_id AND r.suite_version=st.version WHERE r.run_id=%s",
        (run_id,),
    ).fetchall():
        plan = parse_manifest(r["manifest"])
        if plan is not None:
            out[r["task_id"]] = f"{plan['image']}|{bound_exec.RUNNER_HASH}"
    return out


def _analysis_rows(
    rows: list[dict[str, Any]], budgets: dict[str, Any], bound_env: dict[str, str]
) -> list[dict[str, Any]]:
    # Every row carries the scorer environment that scored it, never a neighbour's, so a
    # mismatched scorer cannot be laundered. Unscored bound tasks use their own task image;
    # unscored synthetic trials share the run's single scorer environment.
    synthetic_env = next(
        (
            f"{p['scorer_image']}|{p['scorer_runner_hash']}"
            for p in (r["provenance"] for r in rows)
            if p and p.get("scorer_image")
        ),
        "unscored",
    )

    def environment(r: dict[str, Any]) -> str:
        p = r["provenance"]
        if p and p.get("scorer_image"):
            return f"{p['scorer_image']}|{p['scorer_runner_hash']}"
        return bound_env.get(r["task_id"], synthetic_env)

    return [
        {
            "task_hash": r["task_hash"],
            "seed": r["seed"],
            "trial_id": r["trial_id"],
            "status": "pending" if r["status"] in ("queued", "running") else r["status"],
            "resolved": r["resolved"]
            if r["status"] == "completed" or r["resolved"] is False
            else None,
            "cost_usd": r["cost_micro"] / 1e6 if r["cost_micro"] is not None else None,
            "environment": environment(r),
            "budgets": budgets,
        }
        for r in rows
    ]


def result_rows(conn: Conn, run_id: str) -> list[dict[str, Any]]:
    """Canonical pg-result-row/1 input used by the analysis package."""
    return _analysis_rows(
        _result_records(conn, run_id),
        run_view(conn, run_id)["spec"]["budgets"],
        _bound_envs(conn, run_id),
    )


def results_export(conn: Conn, run_id: str) -> dict[str, Any]:
    """Export trial details and the canonical inputs used for comparison."""
    run = run_view(conn, run_id)
    rows = _result_records(conn, run_id)
    analysis_rows = _analysis_rows(rows, run["spec"]["budgets"], _bound_envs(conn, run_id))
    out = []
    for r in rows:
        prov = r.pop("provenance") or {}
        r["cost_usd"] = (r.pop("cost_micro") or 0) / 1e6
        r["environment"] = (
            f"{prov.get('scorer_image')}|{prov.get('scorer_runner_hash')}" if prov else None
        )
        r["budgets"] = run["spec"]["budgets"]
        r["counts_for_agent_quality"] = r["status"] in AGENT_SIDE
        out.append(r)
    agent = [r for r in out if r["counts_for_agent_quality"]]
    return {
        "schema_version": 1,
        "run": run,
        "results": out,
        "analysis_rows": analysis_rows,
        "summary": {
            "agent_side_trials": len(agent),
            "resolved": sum(1 for r in agent if r["resolved"]),
            "excluded": {
                s: sum(1 for r in out if r["status"] == s)
                for s in ("infra_error", "scorer_error", "cancelled")
                if any(r["status"] == s for r in out)
            },
            "unfinished": sum(1 for r in out if r["status"] in ("queued", "running")),
        },
    }
