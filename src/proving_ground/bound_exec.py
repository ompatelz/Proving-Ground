"""Host side of image-bound task execution (repo export and trusted scoring in a pinned image).

Isolation: every container runs with no network, no host mounts (all input arrives on stdin), all
capabilities dropped, memory/CPU/PID caps from the task plan, and is killed on timeout or cancel.
The agent never shares a container with the scorer and never sees the hidden tests or gold patch:
those are read from ``task_hidden`` only here, after the agent container is gone.

Pinning: the plan's ``name@sha256:...`` must match the local image (never pulled), and the image
label ``pg.base_commit`` must equal the plan's base commit, otherwise the trial is a scorer error.
"""

import hashlib
import json
import subprocess
import threading
import uuid
from dataclasses import dataclass
from importlib import resources
from typing import Any

from proving_ground import sandbox
from proving_ground.binding import MAX_LIMITS, check_limits, evaluate_cases
from proving_ground.scorer import CaseResult, Score

RUNNER_SOURCE = (
    resources.files("proving_ground.agent_runtime")
    .joinpath("bound_runner.py")
    .read_text(encoding="utf-8")
)
RUNNER_HASH = hashlib.sha256(RUNNER_SOURCE.encode()).hexdigest()
REPO_ROOT = "/repo"
EXPORT_LINE = 12_000_000


# `index` tolerates the absent key (images without VOLUMEs); plain .Config.Volumes would error.
VOLUMES_FMT = '{{with index .Config "Volumes"}}{{json .}}{{else}}null{{end}}'
LABEL_FMT = '{{index .Config.Labels "pg.base_commit"}}'


def volume_error(image: str, volumes: dict[str, Any]) -> str:
    return (
        f"image {image} declares VOLUME {sorted(volumes)}: anonymous volumes bypass the read-only "
        "root and the size caps, so such images are unsupported"
    )


def image_volume_error(image: str) -> str:
    """'' if the local image declares no VOLUMEs (or cannot be inspected: run will then fail)."""
    try:
        out = subprocess.run(
            ["docker", "image", "inspect", "--format", VOLUMES_FMT, image],
            capture_output=True, text=True, timeout=20, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if out.returncode != 0:
        return ""
    volumes = json.loads(out.stdout.strip() or "null")
    return volume_error(image, volumes) if volumes else ""


def agent_limits(
    spec_limits: dict[str, Any], plan: dict[str, Any], timeout_s: float
) -> tuple[dict[str, Any], float]:
    """Agent caps are min(run, task plan): a task can only tighten what the run allows."""
    check_limits(plan["limits"])
    lim = plan["limits"]
    return (
        {
            "memory_mb": min(spec_limits["memory_mb"], lim["memory_mb"]),
            "cpus": min(spec_limits["cpus"], lim["cpu_count"]),
            "pids": min(spec_limits["pids"], lim["pids"]),
        },
        min(timeout_s, lim["timeout_s"]),
    )


def resolve_image(ref: str, base_commit: str) -> tuple[str | None, str]:
    """(runnable reference, '') when the local image matches the pinned digest and base commit."""
    digest = ref.split("@", 1)[1]
    for candidate in (ref, digest):
        try:
            out = subprocess.run(
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    "{{.Id}}|" + LABEL_FMT + "|" + VOLUMES_FMT,
                    candidate,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None, "docker image inspect failed"
        if out.returncode != 0:
            continue
        image_id, label, volumes = out.stdout.strip().split("|", 2)
        if candidate == digest and image_id != digest:
            continue  # an image ID reference must be exactly the pinned digest
        if label != base_commit:
            return None, f"image label pg.base_commit={label!r} != plan base_commit"
        if json.loads(volumes):
            return None, volume_error(candidate, json.loads(volumes))
        return candidate, ""
    return None, f"image {ref} is not present locally at the pinned digest"


@dataclass
class Exported:
    files: dict[str, str]
    error: str = ""


def _run(
    image: str,
    request: dict[str, Any],
    *,
    name: str,
    labels: dict[str, str],
    limits: dict[str, Any],
    timeout_s: float,
    stop: threading.Event,
    user: str,
    read_only: bool,
    max_line: int,
    workspace_mb: int | None,
) -> tuple[dict[str, Any] | None, str, str]:
    """(result, outcome, log tail): result is the runner's JSON line or None."""
    marker = f"PG_BOUND:{uuid.uuid4().hex}:"
    run = sandbox.run_agent(
        name=name,
        labels=labels,
        image=image,
        command=["python3", "-B", "-c", RUNNER_SOURCE],
        bundle=json.dumps(request),
        env={},
        marker=marker,
        network=None,
        limits=limits,
        timeout_s=timeout_s,
        stop=stop,
        read_only=read_only,
        user=user,
        max_line=max_line,
        workspace_mb=workspace_mb,
    )
    if run.outcome != "exited" or not run.result_lines:
        return None, run.outcome, run.log_tail
    try:
        data = json.loads(run.result_lines[0][len(marker) :])
    except (ValueError, RecursionError):
        return None, "bad_output", run.log_tail
    return (data if isinstance(data, dict) else None), "exited", run.log_tail


def export_repo(
    image: str, *, name: str, labels: dict[str, str], plan: dict[str, Any], stop: threading.Event
) -> Exported:
    try:
        limits = effective_limits(plan)
    except ValueError as exc:
        return Exported({}, f"scorer_error: {exc}")
    result, outcome, tail = _run(
        image,
        {"mode": "export", "repo_root": REPO_ROOT},
        name=name,
        labels=labels,
        limits=limits,
        timeout_s=min(plan["limits"]["timeout_s"], 300),
        stop=stop,
        user="65534:65534",
        read_only=True,
        max_line=EXPORT_LINE,
        workspace_mb=None,
    )
    if result is None or not isinstance(result.get("files"), dict) or not result["files"]:
        why = result.get("error") if result else outcome
        return Exported({}, f"repo export failed: {why} {tail[-300:]}".strip())
    files = result["files"]
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        return Exported({}, "repo export returned malformed files")
    return Exported(files)


def effective_limits(plan: dict[str, Any]) -> dict[str, Any]:
    lim = plan["limits"]
    check_limits(lim)
    memory = min(int(lim["memory_mb"]), MAX_LIMITS["memory_mb"])
    return {
        "memory_mb": memory,
        "cpus": min(float(lim["cpu_count"]), MAX_LIMITS["cpu_count"]),
        "pids": min(int(lim["pids"]), MAX_LIMITS["pids"]),
        # all writable scratch (32 MB /tmp + this tmpfs) stays at or below half the memory cap, so
        # a runaway writer gets ENOSPC while the runtime keeps at least half the memory
        "workspace_mb": memory // 2 - 32,  # /tmp is a separate 32 MB tmpfs; both count as RAM
    }


def score_bound(
    image: str,
    plan: dict[str, Any],
    hidden: dict[str, Any],
    *,
    replacements: list[list[str]] | None,
    deletions: list[str] | None = None,
    creations: list[str] | None = None,
    gold: bool,
    name: str,
    labels: dict[str, str],
    stop: threading.Event,
    timeout_s: int,
) -> tuple[Score, str]:
    """Score one submission in a fresh container. Returns (Score, scorer_error_or_empty).

    ``outcome`` is one of completed/scorer_timeout/invalid_submission/infra_error or, for
    unusable trusted material, scorer_error (the worker maps it to an excluded status)."""
    try:
        limits = effective_limits(plan)
    except ValueError as exc:
        return Score("scorer_error", None, str(exc)), ""
    request = {
        "mode": "score",
        "repo_root": REPO_ROOT,
        "workspace": "/work",
        "replacements": replacements or [],
        "deletions": deletions or [],
        "creations": creations or [],
        "submission_patch": hidden["gold_patch"] if gold else None,
        "test_patch": hidden["test_patch"],
        "test_files": hidden["test_files"],
        "setup_steps": plan["setup_steps"],
        "command": plan["scoring"]["command"],
        "timeout_s": timeout_s,
    }
    result, outcome, tail = _run(
        image,
        request,
        name=name,
        labels=labels,
        limits=limits,
        timeout_s=timeout_s + 30,
        stop=stop,
        user="65534:65534",  # read-only root; only /tmp and the sized /work tmpfs are writable
        read_only=True,
        max_line=sandbox.MAX_RESULT_LINE,
        workspace_mb=limits["workspace_mb"],
    )
    if result is None:
        if outcome == "timeout":
            return Score("scorer_timeout", None, "scorer exceeded wall-time limit"), ""
        if outcome == "launch_failed":
            return Score("infra_error", None, "docker could not launch the scorer"), ""
        return Score("scorer_error", None, f"scorer produced no result ({outcome})"), tail[-300:]
    if "invalid_submission" in result:
        return Score("invalid_submission", None, str(result["invalid_submission"])), ""
    if "error" in result:
        return Score("scorer_error", None, str(result["error"])[:500]), ""
    if result.get("timeout"):
        return Score("scorer_timeout", None, "scoring command exceeded its time limit"), ""
    log = str(result.get("log", ""))[-1500:]
    exit_code = result.get("exit")
    if exit_code != 0:  # a crashed, killed or failing scorer can never resolve, whatever it wrote
        return Score("completed", False, f"scoring command exit={exit_code}; log: {log[-400:]}"), ""
    try:
        verdict = evaluate_cases(
            plan["scoring"]["fail_to_pass"], plan["scoring"]["pass_to_pass"], result.get("cases")
        )
    except ValueError as exc:
        return Score("completed", False, f"invalid case report: {exc}; log: {log}"), ""
    cases = tuple(
        CaseResult(c["name"], c["status"])
        for c in result["cases"]
        if isinstance(c, dict) and c.get("status") in ("passed", "failed", "error", "skipped")
    )
    detail = (
        f"exit={result.get('exit')} f2p={verdict['f2p_total']} p2p={verdict['p2p_total']}"
        f" missing={verdict['missing'][:5]} not_passed={verdict['not_passed'][:5]}"
    )
    return Score("completed", bool(verdict["resolved"]), detail, cases), ""
