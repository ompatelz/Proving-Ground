"""Result-row validation and strict paired-set construction (storage independent)."""

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from proving_ground.contracts import fingerprint

AGENT_STATUSES = ("completed", "agent_timeout", "agent_budget_exceeded", "agent_error")
EXCLUDED_STATUSES = ("infra_error", "scorer_error", "cancelled", "pending")
ALIASES = {"scored": "completed", "infra_failed": "infra_error"}  # store.py vocabulary


class AnalysisInputError(ValueError):
    """Invalid or non-comparable input; `issues` lists every problem found."""

    def __init__(self, issues: list[str]) -> None:
        super().__init__("; ".join(issues[:10]) + (" ..." if len(issues) > 10 else ""))
        self.issues = issues


@dataclass(frozen=True)
class Trial:
    task_hash: str
    seed: int
    status: str
    resolved: bool | None  # None => excluded from agent-quality counts
    cost_usd: float | None
    environment: str
    budgets: str  # canonical JSON
    trial_id: str | None

    @property
    def key(self) -> tuple[str, int]:
        return (self.task_hash, self.seed)


def _num(row: Mapping[str, Any], name: str, where: str) -> float | None:
    v = row.get(name)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or v < 0:
        raise AnalysisInputError([f"{where}: {name} must be a finite number >= 0, got {v!r}"])
    return float(v)


def normalize_row(row: Mapping[str, Any], where: str = "row") -> Trial:
    """Validate one JSON-serializable result row (schema `pg-result-row/1`, see docs/STATS.md)."""
    task_hash, env = row.get("task_hash"), row.get("environment")
    seed, budgets = row.get("seed"), row.get("budgets")
    if not isinstance(task_hash, str) or not task_hash:
        raise AnalysisInputError([f"{where}: task_hash must be a non-empty string"])
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise AnalysisInputError([f"{where}: seed must be an integer"])
    if not isinstance(env, str) or not env:
        raise AnalysisInputError([f"{where}: environment must be a non-empty string"])
    if not isinstance(budgets, Mapping):
        raise AnalysisInputError([f"{where}: budgets must be an object (may be empty)"])
    status = row.get("status")
    status = ALIASES.get(status, status) if isinstance(status, str) else status
    if status not in AGENT_STATUSES + EXCLUDED_STATUSES:
        raise AnalysisInputError([f"{where}: unknown status {row.get('status')!r}"])
    res = row.get("resolved")
    if res is not None and not isinstance(res, bool):
        raise AnalysisInputError([f"{where}: resolved must be true, false or null"])
    resolved: bool | None
    if status == "completed":
        if res is None:
            raise AnalysisInputError([f"{where}: completed row needs boolean resolved"])
        resolved = res
    elif status in AGENT_STATUSES:
        if res:
            raise AnalysisInputError([f"{where}: {status} row cannot be resolved"])
        resolved = False  # policy: agent-side non-completion is an unresolved outcome
    else:
        resolved = None
    tid = row.get("trial_id")
    try:
        canon = json.dumps(budgets, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AnalysisInputError([f"{where}: budgets not JSON-serializable: {exc}"]) from exc
    return Trial(
        task_hash,
        seed,
        status,
        resolved,
        _num(row, "cost_usd", where),
        env,
        canon,
        tid if isinstance(tid, str) else None,
    )


def normalize_rows(rows: Iterable[Mapping[str, Any]], side: str = "rows") -> list[Trial]:
    return [normalize_row(r, f"{side}[{i}]") for i, r in enumerate(rows)]


@dataclass(frozen=True)
class Pair:
    base: Trial
    candidate: Trial

    @property
    def key(self) -> tuple[str, int]:
        return self.base.key


@dataclass(frozen=True)
class PairedSet:
    pairs: list[Pair]
    exclusions: list[dict[str, Any]]
    n_expected: int
    matched_set_hash: str


def _index(trials: list[Trial], side: str, issues: list[str]) -> dict[tuple[str, int], Trial]:
    out: dict[tuple[str, int], Trial] = {}
    for t in trials:
        if t.key in out:
            issues.append(f"duplicate {side} row for task={t.task_hash} seed={t.seed}")
        out[t.key] = t
    return out


def pair_rows(
    base_rows: Iterable[Mapping[str, Any]],
    candidate_rows: Iterable[Mapping[str, Any]],
    *,
    infra_policy: str = "exclude",
    unmatched: str = "error",
    flaky_tasks: Iterable[str] = (),
    flaky_policy: str = "include",
) -> PairedSet:
    """Strictly pair rows on (task_hash, seed).

    Always errors on duplicates and on environment/budget mismatch for a key. Missing keys error
    unless unmatched="exclude". Infra/scorer/cancelled/pending rows are excluded (and reported)
    unless infra_policy="error". flaky_policy="exclude" drops listed flaky tasks (reported).
    """
    if infra_policy not in ("exclude", "error") or unmatched not in ("exclude", "error"):
        raise ValueError("infra_policy and unmatched must be 'exclude' or 'error'")
    if flaky_policy not in ("include", "exclude"):
        raise ValueError("flaky_policy must be 'include' or 'exclude'")
    issues: list[str] = []
    b = _index(normalize_rows(base_rows, "base"), "base", issues)
    c = _index(normalize_rows(candidate_rows, "candidate"), "candidate", issues)
    flaky = set(flaky_tasks)
    pairs: list[Pair] = []
    excl: list[dict[str, Any]] = []
    ident: list[Any] = []
    for key in sorted(b.keys() | c.keys()):
        bt, ct = b.get(key), c.get(key)
        item = {"task_hash": key[0], "seed": key[1]}
        if bt is None or ct is None:
            side = "base" if bt is None else "candidate"
            if unmatched == "error":
                issues.append(f"unmatched: {side} missing task={key[0]} seed={key[1]}")
            excl.append({**item, "reason": f"missing_{side}"})
            ident.append([*key, None, None])
            continue
        if bt.environment != ct.environment or bt.budgets != ct.budgets:
            issues.append(f"not comparable: environment/budgets differ task={key[0]} seed={key[1]}")
            continue
        ident.append([*key, bt.environment, bt.budgets])
        if bt.resolved is None or ct.resolved is None:
            if infra_policy == "error":
                issues.append(f"excluded outcome not allowed: task={key[0]} seed={key[1]}")
            which = [s for s, t in (("base", bt), ("candidate", ct)) if t.resolved is None]
            excl.append(
                {
                    **item,
                    "reason": "infra_or_missing_outcome",
                    "detail": {s: (bt if s == "base" else ct).status for s in which},
                }
            )
        elif flaky_policy == "exclude" and key[0] in flaky:
            excl.append({**item, "reason": "flaky_excluded"})
        else:
            pairs.append(Pair(bt, ct))
    if issues:
        raise AnalysisInputError(issues)
    return PairedSet(pairs, excl, len(ident), fingerprint(ident))
