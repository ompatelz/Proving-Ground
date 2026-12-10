"""Fresh-container scoring. Never execute submitted Python on the host."""

import hashlib
import json
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal

from proving_ground.contracts import Submission, Task

RUNNER_SOURCE = (Path(__file__).with_name("_runner.py")).read_text(encoding="utf-8")
RUNNER_HASH = hashlib.sha256(RUNNER_SOURCE.encode()).hexdigest()
MAX_RESULT_LINE = 1_000_000
MAX_CASES = 10_000
MAX_NAME = 300
CASE_STATUSES = frozenset({"passed", "failed", "error", "skipped"})


@dataclass(frozen=True)
class CaseResult:
    name: str
    status: Literal["passed", "failed", "error", "skipped"]


@dataclass(frozen=True)
class Score:
    outcome: Literal[
        "completed", "infra_error", "scorer_timeout", "invalid_submission", "scorer_error"
    ]
    resolved: bool | None
    detail: str
    cases: tuple[CaseResult, ...] = ()


def parse_cases(marker_lines: list[str], marker: str) -> tuple[CaseResult, ...]:
    """Validate the single per-test result line; raise ValueError on any protocol violation."""
    if len(marker_lines) != 1:
        raise ValueError(f"expected exactly one result line, found {len(marker_lines)}")
    try:
        raw = json.loads(marker_lines[0][len(marker) :])
    except (ValueError, RecursionError) as exc:
        raise ValueError("result line is not valid JSON") from exc
    if not isinstance(raw, list) or not raw or len(raw) > MAX_CASES:
        raise ValueError("result must be a nonempty list within the case limit")
    cases: list[CaseResult] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"name", "status"}:
            raise ValueError("malformed case")
        name, status = item["name"], item["status"]
        if not isinstance(name, str) or not name or len(name) > MAX_NAME:
            raise ValueError("invalid case name")
        if status not in CASE_STATUSES:
            raise ValueError("invalid case status")
        cases.append(CaseResult(name, status))
    if len({case.name for case in cases}) != len(cases):
        raise ValueError("duplicate case name")
    return tuple(cases)


def _collect_marker_lines(stream: IO[bytes], marker: str, sink: list[str]) -> None:
    """Keep only marker lines; discard other output so untrusted logs cannot exhaust memory."""
    prefix = marker.encode()
    newline = b"\n"
    while True:
        line = stream.readline(MAX_RESULT_LINE + 1)
        if not line:
            return
        if len(line) > MAX_RESULT_LINE and not line.endswith(newline):
            while True:  # drain the rest of an oversize line without storing it
                rest = stream.readline(MAX_RESULT_LINE)
                if not rest or rest.endswith(newline):
                    break
            if line.startswith(prefix):
                sink.append("")  # an oversize result is a protocol violation
            continue
        if line.startswith(prefix) and len(sink) < 3:
            sink.append(line.decode("utf-8", errors="replace").rstrip("\r\n"))


def run_container(command: list[str], marker: str, timeout: int) -> tuple[int, list[str]]:
    """Run one docker command; return its exit code and the bounded marker lines it printed."""
    lines: list[str] = []
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL
    )
    assert process.stdout is not None
    reader = threading.Thread(
        target=_collect_marker_lines, args=(process.stdout, marker, lines), daemon=True
    )
    reader.start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise
    finally:
        reader.join(timeout=5)
        process.stdout.close()
    return code, lines


class DockerScorer:
    def __init__(self, image: str = "python:3.12-slim", timeout: int = 30) -> None:
        if not image or image.startswith("-") or timeout <= 0:
            raise ValueError("Valid image and positive timeout required")
        self.image = image
        self.timeout = timeout

    def score(self, task: Task, submission: Submission) -> Score:
        try:
            files = submission.apply(task)
        except ValueError as exc:
            return Score("invalid_submission", None, str(exc))
        try:
            ready = subprocess.run(
                ["docker", "info"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if ready.returncode != 0:
                return Score("infra_error", None, "Docker engine is unavailable")
        except (OSError, subprocess.TimeoutExpired):
            return Score("infra_error", None, "Docker readiness check failed")
        name = f"pg-score-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory(prefix="pg-score-") as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            for relative, content in files.items():
                target = workspace / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            trusted = root / "trusted"
            trusted.mkdir()
            (trusted / "score.py").write_text(task.scorer, encoding="utf-8")
            (trusted / "runner.py").write_text(RUNNER_SOURCE, encoding="utf-8")
            marker = f"PG_RESULT:{uuid.uuid4().hex}:"
            command = [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--name",
                name,
                "--network=none",
                "--read-only",
                "--user=65534:65534",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--memory=128m",
                "--cpus=1",
                "--pids-limit=32",
                "--log-driver=none",
                "--tmpfs=/tmp:rw,noexec,nosuid,size=16m",
                "--mount",
                f"type=bind,src={workspace},dst=/workspace,readonly",
                "--mount",
                f"type=bind,src={trusted},dst=/trusted,readonly",
                "--workdir=/workspace",
                "--env",
                f"PG_MARKER={marker}",
                self.image,
                "python",
                "-B",
                "/trusted/runner.py",
            ]
            # Only bounded marker lines are retained; all other untrusted output is discarded.
            try:
                code, lines = run_container(command, marker, self.timeout)
                if code in (125, 126, 127):
                    return Score("infra_error", None, "Docker could not launch the scorer")
                try:
                    cases = parse_cases(lines, marker)
                except ValueError as exc:
                    return Score("completed", False, f"exit={code}; no valid result: {exc}")
                passed = code == 0 and all(case.status == "passed" for case in cases)
                return Score("completed", passed, f"exit={code}", cases)
            except FileNotFoundError:
                return Score("infra_error", None, "Docker CLI is unavailable")
            except subprocess.TimeoutExpired:
                return Score("scorer_timeout", None, "Scorer exceeded wall-time limit")
            finally:
                # A timed-out Docker client does not necessarily stop its container.
                try:
                    subprocess.run(
                        ["docker", "rm", "-fv", name],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass  # Engine outages can prevent cleanup; the container name is unique.
