"""Run an agent in an ephemeral, resource-capped Docker sandbox and bound everything it emits.

The agent gets: no host mounts at all (task bundle arrives on stdin), a read-only root, a small
tmpfs, non-root user, no capabilities, CPU/memory/PID caps, and either no network or the single
internal network on which only the budget proxy listens. Its stdout is read through a bounded
reader; only one protocol line and a log tail survive.
"""

import json
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from proving_ground import patching

MAX_RESULT_LINE = 1_000_000
LOG_TAIL_BYTES = 16_384
MAX_TRACE_EVENTS = 500
MAX_REPLACEMENTS = 20
AGENT_SOURCE = (
    resources.files("proving_ground.agent_runtime").joinpath("run.py").read_text(encoding="utf-8")
)
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{12,}|pgt_[A-Za-z0-9_-]{12,}|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{12,}"
    r"|(?<=://)[^/\s@]*:[^/\s@]*(?=@))"  # user:password in a URL / DSN
)


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return SECRET_RE.sub("[REDACTED]", text)


@dataclass
class AgentRun:
    outcome: str  # exited | timeout | stopped | launch_failed
    exit_code: int | None = None
    result_lines: list[str] = field(default_factory=list)
    log_tail: str = ""


def agent_command(adapter: str, config: dict[str, Any]) -> list[str]:
    """mock/naive ship the in-repo runtime via -c; anvil runs the registered command verbatim."""
    if adapter == "anvil":
        return list(config.get("command") or ["anvil-pg-adapter"])  # documented default
    return ["python", "-B", "-c", AGENT_SOURCE, adapter]


def parse_submission(
    line: str, marker: str, secrets: tuple[str, ...]
) -> tuple[list[list[str]] | str, list[dict[str, Any]]]:
    """Like :func:`parse_result`, but also accepts the versioned diff form.

    Returns ``(replacements, trace)`` or, for ``{"patch": {"format": "pg-unified-diff/1",
    "diff": ...}, "trace": ...}``, ``(diff_text, trace)`` (a ``str``) for the host to apply."""
    try:
        data = json.loads(line[len(marker) :])
    except (ValueError, RecursionError) as exc:
        raise ValueError("agent result is not valid JSON") from exc
    if isinstance(data, dict) and set(data) == {"patch", "trace"}:
        patch = data["patch"]
        if (
            not isinstance(patch, dict)
            or set(patch) != {"format", "diff"}
            or patch["format"] != patching.FORMAT
            or not isinstance(patch["diff"], str)
        ):
            raise ValueError(f"patch must be exactly {{format: {patching.FORMAT!r}, diff: str}}")
        _, trace = parse_result(
            marker + json.dumps({"replacements": [], "trace": data["trace"]}), marker, secrets
        )
        return patch["diff"], trace
    return parse_result(line, marker, secrets)


def parse_result(
    line: str, marker: str, secrets: tuple[str, ...]
) -> tuple[list[list[str]], list[dict[str, Any]]]:
    """Validate the agent's protocol line; raise ValueError on any violation."""
    try:
        data = json.loads(line[len(marker) :])
    except (ValueError, RecursionError) as exc:
        raise ValueError("agent result is not valid JSON") from exc
    if not isinstance(data, dict) or set(data) != {"replacements", "trace"}:
        raise ValueError("agent result must have exactly replacements and trace")
    reps, trace = data["replacements"], data["trace"]
    if (
        not isinstance(reps, list)
        or len(reps) > MAX_REPLACEMENTS
        or not all(
            isinstance(r, list) and len(r) == 2 and all(isinstance(x, str) for x in r) for r in reps
        )
    ):
        raise ValueError("invalid replacements")
    if not isinstance(trace, list) or len(trace) > MAX_TRACE_EVENTS:
        raise ValueError("invalid trace")
    clean = []
    for event in trace:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("kind"), str)
            or not isinstance(event.get("summary"), str)
        ):
            raise ValueError("invalid trace event")
        item: dict[str, Any] = {
            # redact the whole value first: truncating first could leave a secret's prefix behind
            "kind": redact(event["kind"], secrets)[:32],
            "summary": redact(event["summary"], secrets)[:2000],
        }
        if isinstance(event.get("tokens"), int):
            item["tokens"] = event["tokens"]
        clean.append(item)
    return reps, clean


def _reader(
    stream: Any,
    marker: bytes,
    lines: list[str],
    tail: deque[bytes],
    size: list[int],
    max_line: int = MAX_RESULT_LINE,
) -> None:
    while True:
        chunk = stream.readline(max_line + 1)
        if not chunk:
            return
        if len(chunk) > MAX_RESULT_LINE and not chunk.endswith(b"\n"):
            while True:  # drain an oversize line without storing it
                rest = stream.readline(MAX_RESULT_LINE)
                if not rest or rest.endswith(b"\n"):
                    break
            if chunk.startswith(marker):
                lines.append("")  # oversize result => protocol violation
            continue
        if chunk.startswith(marker):
            if len(lines) < 3:
                lines.append(chunk.decode("utf-8", "replace").rstrip("\r\n"))
            continue
        tail.append(chunk[:2000])
        size[0] += len(tail[-1])
        while size[0] > LOG_TAIL_BYTES and tail:
            size[0] -= len(tail.popleft())


def docker_ready() -> bool:
    try:
        return (
            subprocess.run(
                ["docker", "info"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def remove_container(name: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-fv", name],  # exactly this container and its anonymous volumes
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def run_agent(
    *,
    name: str,
    labels: dict[str, str],
    image: str,
    command: list[str],
    bundle: str,
    env: dict[str, str],
    marker: str,
    network: str | None,
    limits: dict[str, Any],
    timeout_s: float,
    stop: threading.Event,
    read_only: bool = True,
    user: str = "65534:65534",
    max_line: int = MAX_RESULT_LINE,
    workspace_mb: int | None = None,
) -> AgentRun:
    argv = [
        "docker",
        "run",
        "-i",
        "--rm",
        "--pull=never",
        "--name",
        name,
        f"--network={network or 'none'}",
        *(["--read-only"] if read_only else []),
        f"--user={user}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--memory={limits['memory_mb']}m",
        f"--memory-swap={limits['memory_mb']}m",
        f"--cpus={limits['cpus']}",
        f"--pids-limit={limits['pids']}",
        "--tmpfs=/tmp:rw,noexec,nosuid,size=32m",
        *([f"--tmpfs=/work:rw,nosuid,size={workspace_mb}m"] if workspace_mb else []),
        "--workdir=/tmp",
        "--env",
        "HOME=/tmp",
    ]
    for key, value in labels.items():
        argv += ["--label", f"{key}={value}"]
    for key, value in {**env, "PG_AGENT_MARKER": marker}.items():
        argv += ["--env", f"{key}={value}"]
    argv += [image, *command]
    lines: list[str] = []
    tail: deque[bytes] = deque()
    size = [0]
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
    except OSError:
        return AgentRun("launch_failed")
    assert process.stdin is not None and process.stdout is not None
    reader = threading.Thread(
        target=_reader,
        args=(process.stdout, marker.encode(), lines, tail, size, max_line),
        daemon=True,
    )
    reader.start()

    def feed() -> None:
        try:
            process.stdin.write(bundle.encode())  # type: ignore[union-attr]
            process.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass

    threading.Thread(target=feed, daemon=True).start()
    deadline = time.monotonic() + timeout_s
    outcome = "exited"
    while process.poll() is None:
        if stop.is_set():
            outcome = "stopped"
        elif time.monotonic() > deadline:
            outcome = "timeout"
        if outcome != "exited":
            remove_container(name)  # kills the container; docker client then exits
            break
        time.sleep(0.05)
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
    reader.join(timeout=5)
    code = process.returncode
    if outcome == "exited" and code in (125, 126, 127):
        outcome = "launch_failed"  # docker could not start the sandbox: infrastructure
    return AgentRun(outcome, code, lines, b"".join(tail).decode("utf-8", "replace"))


def list_managed_containers(deployment: str) -> list[tuple[str, str]]:
    """(name, attempt label) of this deployment's agent containers, running or stopped.

    Scoped by deployment id so one engine can safely host several independent platforms
    (e.g. a developer's stack and a CI stack) without sweeping each other's sandboxes."""
    out = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=pg.deployment={deployment}",
            "--format",
            '{{.Names}}	{{.Label "pg.attempt"}}',
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return [tuple(line.split("	", 1)) for line in out.stdout.splitlines() if "	" in line]  # type: ignore[misc]
