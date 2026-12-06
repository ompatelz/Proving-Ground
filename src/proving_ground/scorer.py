"""Fresh-container scoring. Never execute submitted Python on the host."""

import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from proving_ground.contracts import Submission, Task


@dataclass(frozen=True)
class Score:
    outcome: Literal["completed", "infra_error", "scorer_timeout", "invalid_submission"]
    resolved: bool | None
    detail: str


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
                self.image,
                "python",
                "-B",
                "-c",
                "import runpy,sys; sys.path.insert(0,'/workspace'); "
                "runpy.run_path('/trusted/score.py',run_name='__main__')",
            ]
            # Suppress untrusted output rather than buffering unbounded scorer logs.
            try:
                result = subprocess.run(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=self.timeout,
                    check=False,
                )
                if result.returncode in (125, 126, 127):
                    return Score("infra_error", None, "Docker could not launch the scorer")
                return Score("completed", result.returncode == 0, f"exit={result.returncode}")
            except FileNotFoundError:
                return Score("infra_error", None, "Docker CLI is unavailable")
            except subprocess.TimeoutExpired:
                return Score("scorer_timeout", None, "Scorer exceeded wall-time limit")
            finally:
                # A timed-out Docker client does not necessarily stop its container.
                try:
                    subprocess.run(
                        ["docker", "rm", "-f", name],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass  # Engine outages can prevent cleanup; the container name is unique.
