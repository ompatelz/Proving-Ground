# ruff: noqa: E501
"""Write SYNTHETIC offline fixtures for the dashboard (layout/testing only; not results).

Numbers come from a seeded random generator, not from any agent. The stats here are throwaway
placeholders so the fixtures are internally consistent; real values come from the analysis
service. Run: python dashboard/tools/make_fixtures.py
"""

import json
import math
import random
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "fixtures" / "v1"
SEEDS = [0, 1, 2]
TASKS = [f"syn-{i:03d}" for i in range(1, 41)]
NOTE = "SYNTHETIC FIXTURE: generated for UI development; not an evaluation result."


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(c - h, 4), round(c + h, 4)


def mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return round(min(1.0, 2 * tail), 4)


def trial_id(run: str, task: str, seed: int) -> str:
    return f"{run}-{task}-s{seed}"


def make_run(run_id, label, agent, p_by_task, cost_scale, rng, status="completed", done=1.0):
    trials, solved = [], {}
    for task in TASKS:
        for seed in SEEDS:
            tid = trial_id(run_id, task, seed)
            if rng.random() > done:
                trials.append(
                    dict(
                        trial_id=tid,
                        task_id=task,
                        seed=seed,
                        status="running",
                        resolved=None,
                        cost_usd=None,
                        wall_s=None,
                        failure_tags=[],
                        attempts=1,
                    )
                )
                continue
            ok = rng.random() < p_by_task[task]
            infra = rng.random() < 0.02
            solved[(task, seed)] = None if infra else ok
            tags = (
                [] if ok or infra else [rng.choice(["wrong_file", "wrong_fix", "budget_exhausted"])]
            )
            trials.append(
                dict(
                    trial_id=tid,
                    task_id=task,
                    seed=seed,
                    status="infra_failed" if infra else "scored",
                    resolved=None if infra else ok,
                    cost_usd=round(cost_scale * rng.uniform(0.6, 1.5), 4),
                    wall_s=round(rng.uniform(40, 400), 1),
                    failure_tags=tags,
                    attempts=3 if infra else 1,
                )
            )
    scored = [t for t in trials if t["status"] == "scored"]
    k = sum(t["resolved"] for t in scored)
    lo, hi = wilson(k, len(scored)) if scored else (None, None)
    cost = sum(t["cost_usd"] for t in trials if t["cost_usd"])
    prog = {s: sum(t["status"] == s for t in trials) for s in ("running", "scored", "infra_failed")}
    summary = dict(
        n_trials=len(scored),
        resolved=k,
        rate=round(k / len(scored), 4) if scored else None,
        rate_low=lo,
        rate_high=hi,
        interval_method="wilson",
        level=0.95,
        cost_per_trial_usd=round(cost / max(1, len(scored)), 4),
        cost_per_resolved_usd=round(cost / k, 4) if k else None,
        tokens=int(cost * 90000),
        infra_failures=prog["infra_failed"],
        agent_failures=len(scored) - k,
        retries=sum(t["attempts"] - 1 for t in trials),
    )
    run = dict(
        schema_version=1,
        synthetic=True,
        run_id=run_id,
        label=label,
        status=status,
        created_at="2026-12-01T10:00:00Z",
        agent=agent,
        suite=dict(suite_id="synthetic-demo", version="1", hash="fixture0" * 8, task_count=40),
        seeds=SEEDS,
        analysis_version="fixture-0",
        progress=dict(
            queued=0,
            running=prog["running"],
            completed=prog["scored"],
            failed=prog["infra_failed"],
            total=len(trials),
        ),
        summary=summary,
    )
    return run, trials, solved


def agent(name, version, model):
    return dict(
        agent_id=f"{name}-{version}",
        name=name,
        version=version,
        model=model,
        git_sha=("fx" + name.encode().hex() * 10)[:40],
    )


def trajectory(task, ok, rng):
    steps, cum = [], 0.0
    plan = [
        ("model_call", "Read the task and list files", None),
        ("tool_call", "Open the file named in the task", "read_file"),
        ("tool_result", "File contents returned (42 lines)", "read_file"),
        ("model_call", "Decide on a one-line change", None),
        ("tool_call", "Write the edit", "edit_file"),
        ("tool_call", "Run the task tests", "run_tests"),
        (
            "tool_result",
            "All tests passed" if ok else "1 test failed: expected 3, got 2",
            "run_tests",
        ),
    ]
    for i, (kind, summary, tool) in enumerate(plan, 1):
        c = round(rng.uniform(0.002, 0.02), 4) if kind == "model_call" else 0.0
        cum = round(cum + c, 4)
        steps.append(
            dict(
                step=i,
                kind=kind,
                tool=tool,
                summary=summary,
                content=summary,
                cost_usd=c,
                cumulative_cost_usd=cum,
                tokens_in=int(c * 200000),
                tokens_out=int(c * 40000),
                redactions=0,
            )
        )
    # Deliberately unredacted-looking value: the page must mask it defensively.
    steps[1]["content"] = (
        "read_file(path='src/clamp.py') with key sk-fixturefixturefixture1234567890"
    )
    return steps


def trial_detail(run_id, t, rng):
    ok = bool(t["resolved"])
    cases = [
        dict(name="test_inside_range", outcome="passed"),
        dict(name="test_below_min", outcome="passed" if ok else "failed"),
        dict(name="test_above_max", outcome="passed"),
    ]
    return dict(
        schema_version=1,
        synthetic=True,
        trial_id=t["trial_id"],
        run_id=run_id,
        task_id=t["task_id"],
        seed=t["seed"],
        status=t["status"],
        resolved=t["resolved"],
        attempts=[dict(n=1, status="completed", detail="scored in a fresh container")],
        scorer=dict(
            version="fixture-scorer-0",
            command="python -m unittest",
            cases=cases,
            detail="All declared tests passed" if ok else "One declared test failed",
        ),
        trajectory=trajectory(t["task_id"], ok, rng),
        failure_tags=[]
        if ok
        else [
            dict(
                tag=t["failure_tags"][0] if t["failure_tags"] else "wrong_fix",
                source="heuristic",
                classifier_version="fixture-heuristic-0",
                calibrated=False,
            )
        ],
        patch=dict(
            files=[dict(path="src/clamp.py", added=1, removed=1)],
            diff="--- a/src/clamp.py\n+++ b/src/clamp.py\n@@\n-    return x\n+    return max(lo, min(x, hi))\n",
        ),
        artifacts=[dict(artifact_id=f"{t['trial_id']}-patch", kind="patch", size_bytes=212)],
    )


def write(rel, obj):
    p = OUT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def main():
    rng = random.Random(7)
    base_p = {t: rng.choice([0.1, 0.4, 0.7, 0.9, 0.9, 0.55]) for t in TASKS}
    cand_p = {
        t: min(0.97, max(0.03, p + rng.choice([0, 0, 0, 0.3, -0.3, 0.45])))
        for t, p in base_p.items()
    }
    naive_p = {t: p * 0.6 for t, p in base_p.items()}
    live_p = dict(cand_p)
    specs = [
        (
            "run-base",
            "agent-v1 (base)",
            agent("anvil", "v1", "fixture-model-a"),
            base_p,
            0.09,
            "completed",
            1.0,
        ),
        (
            "run-cand",
            "agent-v2 (candidate)",
            agent("anvil", "v2", "fixture-model-a"),
            cand_p,
            0.11,
            "completed",
            1.0,
        ),
        (
            "run-naive",
            "naive baseline",
            agent("naive", "v1", "fixture-model-a"),
            naive_p,
            0.05,
            "completed",
            1.0,
        ),
        (
            "run-live",
            "agent-v2 rerun (in progress)",
            agent("anvil", "v2", "fixture-model-a"),
            live_p,
            0.11,
            "running",
            0.45,
        ),
    ]
    runs, data = [], {}
    for rid, label, ag, p, cs, st, done in specs:
        run, trials, solved = make_run(rid, label, ag, p, cs, rng, st, done)
        runs.append(run)
        data[rid] = (trials, solved)
        write(f"runs/{rid}.json", run)
        write(f"runs/{rid}/trials.json", dict(schema_version=1, synthetic=True, trials=trials))
    write("runs.json", dict(schema_version=1, synthetic=True, note=NOTE, runs=runs))

    (_, bs), (_, cs_) = data["run-base"], data["run-cand"]
    pairs = [
        (t, s)
        for t in TASKS
        for s in SEEDS
        if bs.get((t, s)) is not None and cs_.get((t, s)) is not None
    ]
    both = sum(bs[k] and cs_[k] for k in pairs)
    only_b = sum(bs[k] and not cs_[k] for k in pairs)
    only_c = sum(cs_[k] and not bs[k] for k in pairs)
    neither = len(pairs) - both - only_b - only_c

    def k_of(sol, t):
        return sum(1 for s in SEEDS if sol.get((t, s)))

    flips = []
    for t in TASKS:
        d = k_of(cs_, t) - k_of(bs, t)
        if abs(d) >= 2:
            flips.append(
                dict(
                    task_id=t,
                    direction="fixed" if d > 0 else "broken",
                    base_solved=k_of(bs, t),
                    candidate_solved=k_of(cs_, t),
                    seeds=len(SEEDS),
                    base_trial_id=trial_id("run-base", t, 0),
                    candidate_trial_id=trial_id("run-cand", t, 0),
                )
            )
    # task-level paired bootstrap of the per-task pass-probability difference
    diffs = [(k_of(cs_, t) - k_of(bs, t)) / len(SEEDS) for t in TASKS]
    brng = random.Random(11)
    boots = sorted(sum(brng.choice(diffs) for _ in TASKS) / len(TASKS) for _ in range(2000))
    est = round(sum(diffs) / len(diffs), 4)
    lo, hi = round(boots[50], 4), round(boots[1949], 4)
    disc = (only_b + only_c) / max(1, len(pairs))
    mde = round(2.8 * math.sqrt(disc / len(TASKS)), 4)
    runs_by = {r["run_id"]: r for r in runs}
    verdict = "inconclusive" if abs(est) < mde else ("pass" if lo > -0.03 else "fail")
    comp = dict(
        schema_version=1,
        synthetic=True,
        comparison_id="cmp-demo",
        base=runs_by["run-base"],
        candidate=runs_by["run-cand"],
        matched_set_hash="fixturematched" * 4,
        n_pairs=len(pairs),
        n_tasks=len(TASKS),
        table=dict(both=both, only_base=only_b, only_candidate=only_c, neither=neither),
        method=dict(name="mcnemar_exact + task bootstrap", version="fixture-0"),
        p_value=mcnemar_exact(only_b, only_c),
        estimate=dict(diff=est, low=lo, high=hi, level=0.95),
        mde=dict(
            value=mde,
            alpha=0.05,
            power=0.8,
            baseline_rate=runs_by["run-base"]["summary"]["rate"],
            n=len(TASKS),
            method="fixture_placeholder",
            assumptions="Placeholder formula for layout only; not the analysis service.",
        ),
        cost=dict(
            delta_per_resolved_usd=round(
                (runs_by["run-cand"]["summary"]["cost_per_resolved_usd"] or 0)
                - (runs_by["run-base"]["summary"]["cost_per_resolved_usd"] or 0),
                4,
            ),
            delta_ci=None,
        ),
        flip_rule="A task flips when its solved-seed count changes by 2 or more of 3 seeds.",
        flips=flips,
        excluded=[
            dict(task_id=t, reason="infrastructure failure in at least one paired trial")
            for t in TASKS
            if any(bs.get((t, s)) is None or cs_.get((t, s)) is None for s in SEEDS)
        ],
        gate=dict(
            verdict=verdict,
            policy_id="fixture-policy",
            policy_version="0",
            thresholds=dict(min_lower_bound_diff=-0.03, max_cost_increase_pct=25),
            reasons=[
                "The observed change is smaller than the smallest effect this suite can detect."
            ]
            if verdict == "inconclusive"
            else ["Lower bound of the interval is below the policy threshold."],
        ),
    )
    write("comparisons/cmp-demo.json", comp)
    write(
        "comparisons.json",
        dict(
            schema_version=1,
            synthetic=True,
            comparisons=[
                dict(
                    comparison_id="cmp-demo",
                    base_run_id="run-base",
                    candidate_run_id="run-cand",
                    created_at="2026-12-02T09:00:00Z",
                    verdict=verdict,
                    synthetic=True,
                )
            ],
        ),
    )

    drng = random.Random(3)
    want = {f["base_trial_id"] for f in flips} | {f["candidate_trial_id"] for f in flips}
    for rid in ("run-base", "run-cand"):
        for t in data[rid][0]:
            if t["trial_id"] in want or t["task_id"] == "syn-001":
                write(f"trials/{t['trial_id']}.json", trial_detail(rid, t, drng))


if __name__ == "__main__":
    main()
