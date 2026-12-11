"""Persist paired comparisons and gate checks; statistics come from ``proving_ground.analysis``.

The platform only (1) maps stored task-level results to ``pg-result-row/1`` rows, (2) calls the
analysis package, (3) stores its output verbatim and immutably, and (4) renders the dashboard/action
contract shape. No statistic is computed here. Runs must be terminal (no queued/running trials)."""

import hashlib
import importlib
import math
from typing import Any

from psycopg.types.json import Jsonb

from proving_ground.contracts import fingerprint
from proving_ground.db import Conn
from proving_ground.registry import Conflict, RegistryError, run_view
from proving_ground.views import result_rows


def _analysis() -> Any:
    try:
        return importlib.import_module("proving_ground.analysis")
    except ImportError as exc:  # the analysis package ships separately (PR 8)
        raise NotImplementedError(
            "proving_ground.analysis is not installed in this deployment"
        ) from exc


def _tasks_by_hash(conn: Conn, *run_ids: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT DISTINCT task_hash, task_id FROM trials WHERE run_id = ANY(%s)", (list(run_ids),)
    )
    return {r["task_hash"]: r["task_id"] for r in rows.fetchall()}


def _controls(conn: Conn, run_ids: list[str]) -> dict[str, Any]:
    """Trusted-controls evidence behind these runs, checked per run against the scorer environment
    that actually scored each of its completed trials: a control pass for one image/runner never
    authorises metrics produced under another."""
    from proving_ground.binding import controls_state, trial_environment, verified_pairs

    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for run_id in run_ids:
        r = conn.execute(
            "SELECT suite_id, suite_version FROM runs WHERE run_id=%s", (run_id,)
        ).fetchone()
        if r is None:
            continue
        key = (r["suite_id"], r["suite_version"])
        entry = seen.setdefault(
            key,
            {
                "suite": f"{key[0]}@{key[1]}",
                "policy": "",
                "verified": True,
                "environment_match": True,
            },
        )
        s = controls_state(conn, *key)
        entry["policy"] = s["controls_policy"]
        ok = s["controls_verified"]
        match = True
        if ok:
            covered = verified_pairs(conn, *key)
            for t in conn.execute(
                "SELECT t.task_hash, r.provenance FROM trials t JOIN results r USING (trial_id)"
                " WHERE t.run_id=%s AND t.status='completed'",
                (run_id,),
            ).fetchall():
                if (t["task_hash"], trial_environment(t["provenance"])) not in covered:
                    match = False
                    break
        entry["verified"] = entry["verified"] and ok and match
        entry["environment_match"] = entry["environment_match"] and (match or not ok)
    suites = list(seen.values())
    return {
        "verified": bool(suites) and all(s["verified"] for s in suites),
        "waived": any(s["policy"] == "waived" for s in suites),
        "suites": suites,
    }


def _fail_closed(conn: Conn, row: dict[str, Any], gate: dict[str, Any]) -> dict[str, Any]:
    """Withhold a stored 'pass' unless trusted gold/empty controls back it now. Applied when a gate
    is read, never written, so later verification or revocation is honored."""
    ids = [row["base_run_id"], row["candidate_run_id"]]
    if gate["verdict"] != "pass" or _controls(conn, ids)["verified"]:
        return gate
    return {
        **gate,
        "verdict": "inconclusive",
        "reasons": [*gate["reasons"], "controls not verified (waived or missing): pass withheld"],
    }


def create_comparison(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "client_request_id",
        "base_run_id",
        "candidate_run_id",
        "confidence",
        "bootstrap_seed",
        "bootstrap_resamples",
        "mde_assumptions",
        "schema_version",
    }
    if set(body) - allowed or not {"client_request_id", "base_run_id", "candidate_run_id"} <= set(
        body
    ):
        raise RegistryError(f"comparison fields must be within {sorted(allowed)}")
    request_id, request_hash = body["client_request_id"], fingerprint(body)
    if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
        raise RegistryError("client_request_id must be a string of 1..128 characters")
    existing = conn.execute(
        "SELECT comparison_id, request_hash FROM comparisons WHERE request_id=%s", (request_id,)
    ).fetchone()
    if existing:
        if existing["request_hash"] != request_hash:
            raise Conflict("client_request_id was already used for a different comparison")
        return comparison_view(conn, existing["comparison_id"]) | {"created": False}
    confidence = body.get("confidence", 0.9)
    resamples = body.get("bootstrap_resamples", 2000)
    seed = body.get("bootstrap_seed", 0)
    if (
        not isinstance(confidence, float | int)
        or not 0 < confidence < 1
        or type(resamples) is not int
        or not 100 <= resamples <= 10_000
        or type(seed) is not int
    ):
        raise RegistryError(
            "confidence in (0,1), bootstrap_resamples in [100,10000], integer bootstrap_seed"
        )
    mde_assumptions = body.get("mde_assumptions", {})
    if not isinstance(mde_assumptions, dict) or set(mde_assumptions) - {
        "discordance",
        "task_concentration",
        "effect_sd",
    }:
        raise RegistryError("mde_assumptions accepts discordance, task_concentration, effect_sd")
    views = []
    for key in ("base_run_id", "candidate_run_id"):
        view = run_view(conn, body[key])  # KeyError -> 404
        if view["progress"]["queued"] or view["progress"]["running"]:
            raise Conflict(f"{key} has unfinished trials; compare only terminal runs")
        views.append(view)
    base, cand = views
    unverified = [
        s["suite"]
        + ("" if s["environment_match"] else " (scorer environment differs from controls)")
        for s in _controls(conn, [base["run_id"], cand["run_id"]])["suites"]
        if s["policy"] == "required" and not s["verified"]
    ]
    if unverified:  # fail closed: no trusted evidence for the environment that scored these runs
        raise Conflict(f"no verified gold/empty controls for {', '.join(unverified)}")
    if base["suite"]["hash"] != cand["suite"]["hash"]:
        raise RegistryError(
            "runs were made on different suite versions; the primary comparison needs identical tasks"
        )
    analysis = _analysis()
    try:
        comparison = analysis.compare(
            result_rows(conn, base["run_id"]),
            result_rows(conn, cand["run_id"]),
            confidence=float(confidence),
            bootstrap_resamples=resamples,
            bootstrap_seed=seed,
        )
    except analysis.AnalysisInputError as exc:
        raise RegistryError(f"runs are not comparable: {'; '.join(map(str, exc.issues))}") from exc
    except ValueError as exc:  # e.g. every pair excluded (all-infra runs): a clean 422, not a 500
        raise RegistryError(f"runs are not comparable: {exc}") from exc
    mde = importlib.import_module("proving_ground.analysis.power").mde_for_comparison(
        comparison, **mde_assumptions
    )
    comparison_id = hashlib.sha256((request_id + request_hash).encode()).hexdigest()[:32]
    conn.execute(
        "INSERT INTO comparisons (comparison_id, request_id, request_hash, base_run_id, candidate_run_id,"
        " matched_set_hash, confidence, params, analysis, mde) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            comparison_id,
            request_id,
            request_hash,
            base["run_id"],
            cand["run_id"],
            comparison["matched_set_hash"],
            float(confidence),
            Jsonb({"bootstrap_resamples": resamples, "bootstrap_seed": seed}),
            Jsonb(comparison),
            Jsonb(mde),
        ),
    )
    return comparison_view(conn, comparison_id) | {"created": True}


def _shape(conn: Conn, row: dict[str, Any], gate: dict[str, Any] | None = None) -> dict[str, Any]:
    a, names = row["analysis"], _tasks_by_hash(conn, row["base_run_id"], row["candidate_run_id"])
    est, table, mde = a["estimate"], a["paired_table"], row["mde"]
    lo, hi = est["ci"] if est["ci"] else (None, None)
    cost = a["cost"]["metrics"]
    cb, cc = (
        cost["cost_per_resolved_base"]["estimate"],
        cost["cost_per_resolved_candidate"]["estimate"],
    )
    flips = [
        {
            "task_id": names.get(t["task_hash"], t["task_hash"]),
            "direction": "fixed" if t["change"] == "improved" else "broken",
            "base_solved": t["base_resolved"],
            "candidate_solved": t["candidate_resolved"],
            "seeds": t["n_pairs"],
            "base_trial_id": (t["base_trial_ids"] or [None])[0],
            "candidate_trial_id": (t["candidate_trial_ids"] or [None])[0],
        }
        for t in a["tasks"]
        if t["change"] != "unchanged"
    ]
    excluded = [
        {
            "task_id": names.get(str(i.get("task_hash")), i.get("task_hash"))
            if isinstance(i, dict)
            else str(i),
            "reason": i.get("reason", "excluded") if isinstance(i, dict) else "excluded",
        }
        for i in a["exclusions"]["items"]
    ]
    result = mde.get("result") or {}
    out = {
        "schema_version": 1,
        "comparison_id": row["comparison_id"],
        "created_at": row["created_at"].isoformat(),
        "base_run_id": row["base_run_id"],
        "candidate_run_id": row["candidate_run_id"],
        "base": run_view(conn, row["base_run_id"]),
        "candidate": run_view(conn, row["candidate_run_id"]),
        "matched_set_hash": row["matched_set_hash"],
        "n_pairs": a["design"]["n_pairs"],
        "table": {
            "both": table["both"],
            "only_base": table["base_only"],
            "only_candidate": table["candidate_only"],
            "neither": table["neither"],
        },
        "method": {"name": est["method"], "version": a["analysis_version"]},
        "p_value": est.get("p_value_two_sided"),
        "estimate": {"diff": est["difference"], "low": lo, "high": hi, "level": est["confidence"]},
        "design_support": a["design_support"],
        "mde": {
            "status": mde["status"],
            "reason": mde.get("reason"),
            "value": result.get("mde"),
            "alpha": result.get("alpha"),
            "power": result.get("target_power"),
            "baseline_rate": (result.get("assumptions") or {}).get("p_base"),
            "n": (result.get("assumptions") or {}).get("n_tasks"),
            "assumptions": result.get("assumptions"),
            "assumption_source": mde.get("assumption_source", "comparison_request"),
            "design": mde.get("design"),
            "note": result.get("note"),
        },
        "cost": {
            "delta_per_resolved_usd": None if cb is None or cc is None else cc - cb,
            "complete": a["cost"]["complete"],
        },
        "flip_rule": "task flips when its pass fraction over the paired seeds changes; fixed = candidate higher, broken = lower",
        "flips": flips,
        "excluded": excluded,
        "analysis": a,
        "synthetic": False,
    }
    out["synthetic"] = bool(out["base"]["synthetic"] or out["candidate"]["synthetic"])
    out["gate"] = gate
    out["controls"] = _controls(conn, [row["base_run_id"], row["candidate_run_id"]])
    return out


def comparison_view(conn: Conn, comparison_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM comparisons WHERE comparison_id=%s", (comparison_id,)
    ).fetchone()
    if row is None:
        raise KeyError("comparison")
    gates = conn.execute(
        "SELECT policy_id, policy_digest, gate FROM gate_checks WHERE comparison_id=%s"
        " ORDER BY created_at DESC LIMIT 1",
        (comparison_id,),
    ).fetchone()
    if gates is None:
        return _shape(conn, row, None)
    gate = _fail_closed(conn, row, gates["gate"])
    pinned = {**row, "mde": gates["gate"]["evidence"]["mde"] or row["mde"]}  # labelled by source
    return _shape(conn, pinned, _gate_shape(gates["policy_id"], gate))


def list_comparisons(conn: Conn, limit: int, offset: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.comparison_id, c.base_run_id, c.candidate_run_id, c.created_at, g.gate->>'verdict' AS verdict"
        " FROM comparisons c LEFT JOIN LATERAL (SELECT gate FROM gate_checks WHERE comparison_id=c.comparison_id"
        " ORDER BY created_at DESC LIMIT 1) g ON true ORDER BY c.created_at DESC, c.comparison_id LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    return [
        {
            "comparison_id": r["comparison_id"],
            "base_run_id": r["base_run_id"],
            "candidate_run_id": r["candidate_run_id"],
            "created_at": r["created_at"].isoformat(),
            "verdict": "inconclusive"
            if r["verdict"] == "pass"
            and not _controls(conn, [r["base_run_id"], r["candidate_run_id"]])["verified"]
            else r["verdict"],
        }
        for r in rows
    ]


def list_policies(conn: Conn, limit: int, offset: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT policy_id, digest AS version, created_at FROM policies"
        " ORDER BY created_at DESC, policy_id LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    for r in rows:
        r["created_at"] = r["created_at"].isoformat()
    return rows


def policy_view(conn: Conn, policy_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT policy_id, digest AS version, policy, created_at FROM policies WHERE policy_id=%s",
        (policy_id,),
    ).fetchone()
    if row is None:
        raise KeyError("policy")
    row["created_at"] = row["created_at"].isoformat()
    return {"schema_version": 1, **row}


def register_policy(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    analysis = _analysis()
    try:
        policy = analysis.GatePolicy.from_dict(body)
    except (ValueError, TypeError) as exc:
        raise RegistryError(f"invalid gate policy: {exc}") from exc
    row = conn.execute("SELECT digest FROM policies WHERE policy_id=%s", (policy.name,)).fetchone()
    if row:
        if row["digest"] != policy.digest:
            raise Conflict(
                f"policy {policy.name} exists with different thresholds; register a new name"
            )
        return {
            "schema_version": 1,
            "policy_id": policy.name,
            "version": policy.digest,
            "created": False,
        }
    conn.execute(
        "INSERT INTO policies (policy_id, digest, policy) VALUES (%s,%s,%s)",
        (policy.name, policy.digest, Jsonb(policy.to_dict())),
    )
    return {
        "schema_version": 1,
        "policy_id": policy.name,
        "version": policy.digest,
        "created": True,
    }


def _gate_shape(policy_id: str, gate: dict[str, Any]) -> dict[str, Any]:
    return {
        "verdict": gate["verdict"],
        "policy_id": policy_id,
        "policy_version": gate["policy_digest"],
        "thresholds": gate["policy"],
        "reasons": gate["reasons"],
        "raw": gate,
    }


def check_gate(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    if set(body) - {"comparison_id", "policy_id", "schema_version"} or not {
        "comparison_id",
        "policy_id",
    } <= set(body):
        raise RegistryError("gate check takes comparison_id and policy_id")
    analysis = _analysis()
    row = conn.execute(
        "SELECT * FROM comparisons WHERE comparison_id=%s", (body["comparison_id"],)
    ).fetchone()
    pol = conn.execute("SELECT * FROM policies WHERE policy_id=%s", (body["policy_id"],)).fetchone()
    if row is None:
        raise KeyError("comparison")
    if pol is None:
        raise KeyError("policy")
    policy = analysis.GatePolicy.from_dict(pol["policy"])
    done = conn.execute(
        "SELECT gate, analysis FROM gate_checks WHERE comparison_id=%s AND policy_id=%s AND"
        " policy_digest=%s",
        (row["comparison_id"], pol["policy_id"], pol["digest"]),
    ).fetchone()
    if done:
        gate, used = done["gate"], done["analysis"]
    else:
        used = row["analysis"]
        if row["confidence"] != policy.confidence:
            # Recompute from the frozen task-level rows at the policy's confidence (deterministic seed).
            params = row["params"]
            used = analysis.compare(
                result_rows(conn, row["base_run_id"]),
                result_rows(conn, row["candidate_run_id"]),
                confidence=policy.confidence,
                bootstrap_resamples=params["bootstrap_resamples"],
                bootstrap_seed=params["bootstrap_seed"],
            )
        mde = row["mde"]
        if policy.mde_assumptions is not None:  # the policy's declared, versioned assumptions rule
            mde = {
                **importlib.import_module("proving_ground.analysis.power").mde_for_comparison(
                    used, **policy.mde_assumptions
                ),
                "assumption_source": f"policy:{pol['policy_id']}@{pol['digest'][:12]}",
            }
        gate = analysis.evaluate_gate(used, policy, mde=mde)
        conn.execute(
            "INSERT INTO gate_checks (comparison_id, policy_id, policy_digest, analysis, gate)"
            " VALUES (%s,%s,%s,%s,%s)",
            (row["comparison_id"], pol["policy_id"], pol["digest"], Jsonb(used), Jsonb(gate)),
        )
    gate = _fail_closed(conn, row, gate)
    mde_used = gate["evidence"]["mde"] or row["mde"]  # the stored check pins its own MDE
    shaped = _shape(
        conn, {**row, "analysis": used, "mde": mde_used}, _gate_shape(pol["policy_id"], gate)
    )
    est = shaped["estimate"]
    return {
        "schema_version": 1,
        "verdict": gate["verdict"],
        "reasons": gate["reasons"],
        "policy": {"id": pol["policy_id"], "version": pol["digest"], "thresholds": pol["policy"]},
        "estimate": est,
        "n_pairs": shaped["n_pairs"],
        "mde": {
            "value": shaped["mde"]["value"],
            "assumptions": shaped["mde"]["assumptions"],
            "status": shaped["mde"]["status"],
            "reason": shaped["mde"]["reason"],
        },
        "cost": shaped["cost"],
        "flips": [{"task_id": f["task_id"], "direction": f["direction"]} for f in shaped["flips"]],
        "comparison_id": row["comparison_id"],
        "base_run_id": row["base_run_id"],
        "candidate_run_id": row["candidate_run_id"],
        "synthetic": shaped["synthetic"],
        "design_support": shaped["design_support"],
        "gate": gate,
        "analysis": used,
        "controls": shaped["controls"],
    }


def _scorer_reruns(conn: Conn, run_id: str) -> dict[str, Any]:
    """Scorer flakiness from the optional reruns, judged against the authoritative first result.

    A trial is *flaky* only when a rerun scored in the same effective scorer environment and
    completed normally, yet differs from the first result in outcome, resolution or canonical case
    set. Reruns in another environment (moved tag, new runner) or that hit infrastructure errors are
    *not comparable*; fewer observations than configured is *incomplete*. Neither counts as stable."""
    from proving_ground.binding import trial_environment

    configured = int(run_view(conn, run_id)["spec"].get("scorer_reruns", 0))
    trials = {
        r["trial_id"]: r
        for r in conn.execute(
            "SELECT t.trial_id, t.task_id, r.resolved, r.cases, r.provenance FROM trials t"
            " JOIN results r USING (trial_id) WHERE t.run_id=%s AND t.status='completed'",
            (run_id,),
        ).fetchall()
    }
    obs: dict[str, list[dict[str, Any]]] = {}
    for o in conn.execute(
        "SELECT s.trial_id, s.rerun_no, s.outcome, s.resolved, s.cases_digest, s.environment"
        " FROM scorer_reruns s JOIN trials t USING (trial_id) WHERE t.run_id=%s"
        " ORDER BY s.trial_id, s.rerun_no",
        (run_id,),
    ).fetchall():
        obs.setdefault(o["trial_id"], []).append(o)
    counts = {"stable": 0, "flaky": 0, "incomplete": 0, "not_comparable": 0}
    flaky: list[dict[str, Any]] = []
    for tid, rows in obs.items():
        first = trials.get(tid)
        if first is None:
            continue
        prov = first["provenance"] or {}
        first_digest = fingerprint(sorted((c["name"], c["status"]) for c in first["cases"]))
        first_env = trial_environment(prov)
        comparable = [
            o
            for o in rows
            if o["environment"] == first_env and o["outcome"] == prov.get("scorer_outcome")
        ]
        diff = [
            o for o in comparable if o["resolved"] != first["resolved"] or o["cases_digest"] != first_digest
        ]  # fmt: skip
        if diff:
            state = "flaky"
        elif len(comparable) < len(rows):
            state = "not_comparable"
        elif len(rows) < configured:
            state = "incomplete"
        else:
            state = "stable"
        counts[state] += 1
        if state == "flaky":
            flaky.append(
                {
                    "trial_id": tid,
                    "task_id": first["task_id"],
                    "first_resolved": first["resolved"],
                    "reruns": [
                        {
                            "rerun_no": o["rerun_no"],
                            "outcome": o["outcome"],
                            "resolved": o["resolved"],
                        }
                        for o in rows
                    ],
                }
            )
    counts["incomplete"] += (
        sum(1 for t, r in trials.items() if t not in obs and (r["provenance"] or {}).get("scorer_outcome") in ("completed", "scorer_timeout"))
        if configured
        else 0
    )  # fmt: skip
    return {
        "configured": configured,
        "trials_rerun": len(obs),
        "observations": sum(len(v) for v in obs.values()),
        "stable_trials": counts["stable"],
        "flaky_trials": counts["flaky"],
        "incomplete_trials": counts["incomplete"],
        "not_comparable_trials": counts["not_comparable"],
        "flaky": flaky[:50],
        "note": "extra scoring passes of the same submission; the first result stays authoritative."
        " Only same-environment, normally completed reruns can show flakiness; incomplete or"
        " not-comparable trials are never reported as stable.",
    }


def flakiness_view(conn: Conn, run_id: str, confidence: float) -> dict[str, Any]:
    """Observed outcome consistency (analysis.consistency_summary) plus latency of agent-side trials.

    Repeated seeds of one task are agent variability; this platform stores one result per trial, so
    scoring flakiness (re-scoring the same trial) is only observable if rows are imported twice.
    """
    analysis = _analysis()
    rows = result_rows(conn, run_id)
    summary = analysis.consistency_summary(rows, confidence)
    ms = sorted(
        r["duration_ms"]
        for r in conn.execute(
            "SELECT r.duration_ms FROM results r JOIN trials t USING (trial_id)"
            " WHERE t.run_id=%s AND t.status IN"
            " ('completed','agent_timeout','agent_budget_exceeded','agent_error')",
            (run_id,),
        ).fetchall()
    )

    def pct(q: float) -> int | None:  # nearest rank
        return ms[max(0, math.ceil(q * len(ms)) - 1)] if ms else None

    return {
        "schema_version": 1,
        "run_id": run_id,
        "confidence": confidence,
        "consistency": summary,
        "scorer_reruns": _scorer_reruns(conn, run_id),
        "latency_ms": {
            "n": len(ms),
            "p50": pct(0.5),
            "p95": pct(0.95),
            "max": ms[-1] if ms else None,
        },
    }
