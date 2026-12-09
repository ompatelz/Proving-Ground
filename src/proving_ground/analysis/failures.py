"""Heuristic failure tags over structured trajectories, plus a judge-calibration interface.

Trajectory schema `pg-trajectory/0` is PROVISIONAL (the adapter trace format F6 is not yet
fixed): {"status", "resolved", "gold_files"?: [path], "events": [{"type": "tool_call", "tool",
"args": {...}, "ok"?: bool, "output"?: str, "error"?: str}]}.
"""

import json
import math
import random
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from proving_ground.analysis.stats import percentile_interval, wilson

HEURISTICS_VERSION = "failure-heuristics/1"
TAXONOMY = (
    "wrong_file_located",
    "correct_file_wrong_fix",
    "edit_application_failure",
    "misread_test",
    "budget_exhausted",
    "timeout",
    "infinite_loop",
    "environment_problem",
    "unclassified",
)
NOT_HEURISTIC = ("misread_test",)  # needs human review or a calibrated judge
EDIT_TOOLS = frozenset({"edit", "write", "apply_patch", "str_replace"})
ENV_PATTERN = re.compile(
    r"ModuleNotFoundError|command not found|Connection refused|No space left|"
    r"Permission denied|Name or service not known",
    re.I,
)


def tag_trajectory(traj: Mapping[str, Any], *, loop_threshold: int = 5) -> dict[str, Any]:
    """Deterministic rule tags with evidence for an UNRESOLVED trial. Tags are hypotheses."""
    if traj.get("resolved") is True:
        return {"heuristics_version": HEURISTICS_VERSION, "tags": [], "note": "resolved"}
    status = traj.get("status")
    events = [e for e in traj.get("events", []) if e.get("type") == "tool_call"]
    tags: list[dict[str, Any]] = []

    def add(tag: str, **evidence: Any) -> None:
        tags.append({"tag": tag, "evidence": evidence})

    if status == "agent_budget_exceeded":
        add("budget_exhausted", status=status)
    if status == "agent_timeout":
        add("timeout", status=status)
    calls = Counter((e.get("tool"), json.dumps(e.get("args"), sort_keys=True)) for e in events)
    if calls and (top := calls.most_common(1)[0])[1] >= loop_threshold:
        add("infinite_loop", tool=top[0][0], repeats=top[1], threshold=loop_threshold)
    edits = [e for e in events if e.get("tool") in EDIT_TOOLS]
    failed = [e for e in edits if e.get("ok") is False]
    if failed and (len(failed) >= 2 or edits[-1].get("ok") is False):
        add("edit_application_failure", failed_edits=len(failed), total_edits=len(edits))
    env_hits = [
        i
        for i, e in enumerate(events)
        if e.get("ok") is False
        and ENV_PATTERN.search(f"{e.get('error') or ''}{e.get('output') or ''}")
    ]
    if env_hits or status in ("infra_error", "scorer_error"):
        add("environment_problem", event_indexes=env_hits, status=status)
    gold = traj.get("gold_files")
    if gold:
        ok_paths = {
            str((e.get("args") or {}).get("path")) for e in edits if e.get("ok") is not False
        }
        if ok_paths and not ok_paths & set(gold):
            add("wrong_file_located", edited=sorted(ok_paths), gold=sorted(gold))
        elif ok_paths & set(gold) and not failed:
            add("correct_file_wrong_fix", edited=sorted(ok_paths & set(gold)))
    if not tags:
        add("unclassified", reason="no heuristic matched")
    return {"heuristics_version": HEURISTICS_VERSION, "tags": tags}


class FailureJudge(Protocol):
    """Optional classifier (e.g. an LLM). Must expose a version; never trusted uncalibrated."""

    version: str

    def classify(self, trajectory: Mapping[str, Any]) -> str: ...


def cohens_kappa(a: Sequence[str], b: Sequence[str]) -> float | None:
    """Unweighted Cohen's kappa; None when chance agreement is 1 (kappa undefined)."""
    n = len(a)
    if n == 0 or n != len(b):
        raise ValueError("need two equal-length, non-empty label lists")
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in ca.keys() | cb.keys()) / n**2
    return None if pe == 1 else (po - pe) / (1 - pe)


def calibrate(
    judge_version: str,
    judge_labels: Sequence[str],
    human_labels: Sequence[str],
    *,
    min_labels: int = 50,
    confidence: float = 0.95,
    resamples: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """Compare a judge/heuristic with HUMAN labels. Agreement claims are blocked below
    `min_labels` (default 50, the source brief's hand-label target). Labels must be supplied by
    real reviewers; nothing here generates or assumes them."""
    n = len(human_labels)
    kappa = cohens_kappa(judge_labels, human_labels)
    agree = sum(x == y for x, y in zip(judge_labels, human_labels, strict=True))
    rng = random.Random(seed)
    ks = []
    for _ in range(resamples):
        idx = rng.choices(range(n), k=n)
        k = cohens_kappa([judge_labels[i] for i in idx], [human_labels[i] for i in idx])
        if k is not None and not math.isnan(k):
            ks.append(k)
    allowed = n >= min_labels
    return {
        "schema": "pg-judge-calibration/1",
        "judge_version": judge_version,
        "n_labels": n,
        "min_labels": min_labels,
        "agreement_claim_allowed": allowed,
        "reason": None if allowed else f"only {n} human labels; need >= {min_labels}",
        "observed_agreement": agree / n,
        "agreement_wilson_ci": list(wilson(agree, n, confidence)),
        "cohens_kappa": kappa,
        "kappa_bootstrap_ci": list(percentile_interval(ks, confidence)) if len(ks) > 1 else None,
        "confusion": {
            f"{h}->{j}": c
            for (h, j), c in sorted(Counter(zip(human_labels, judge_labels, strict=True)).items())
        },
    }
