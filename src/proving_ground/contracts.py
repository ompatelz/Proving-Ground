"""Immutable, content-addressed inputs for the first synthetic evaluation slice."""

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def validate_path(path: str) -> None:
    parsed = PurePosixPath(path)
    if (
        not path
        or parsed.is_absolute()
        or "\\" in path
        or ":" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError(f"Unsafe repository path: {path!r}")


@dataclass(frozen=True)
class Task:
    task_id: str
    suite_version: str
    files: tuple[tuple[str, str], ...]
    writable_paths: tuple[str, ...]
    scorer: str
    issue: str = ""  # shown to agents; omitted from the digest when empty (v1 hashes unchanged)

    def __post_init__(self) -> None:
        if not self.task_id or not self.suite_version or not self.scorer:
            raise ValueError("Task identity and scorer are required")
        paths = [path for path, _ in self.files]
        for path in (*paths, *self.writable_paths):
            validate_path(path)
        if len(paths) != len(set(paths)):
            raise ValueError("Duplicate task file")
        if not self.writable_paths or not set(self.writable_paths) <= set(paths):
            raise ValueError("Writable paths must name existing task files")

    @property
    def digest(self) -> str:
        spec = asdict(self)
        spec["files"] = sorted(self.files)
        spec["writable_paths"] = sorted(self.writable_paths)
        if not spec["issue"]:
            del spec["issue"]
        return fingerprint(spec)


@dataclass(frozen=True)
class Submission:
    """Full-file replacements for declared paths; unified-diff adapter comes later."""

    replacements: tuple[tuple[str, str], ...] = ()

    def apply(self, task: Task) -> dict[str, str]:
        files = dict(task.files)
        seen: set[str] = set()
        for path, content in self.replacements:
            validate_path(path)
            if path not in task.writable_paths or path in seen:
                raise ValueError(f"Protected or duplicate path: {path}")
            if len(content.encode()) > 100_000:
                raise ValueError("Replacement exceeds 100 KB limit")
            seen.add(path)
            files[path] = content
        return files


def trial_id(task: Task, agent_version: str, seed: int) -> str:
    if not agent_version or type(seed) is not int or seed < 0:
        raise ValueError("Agent version and nonnegative integer seed required")
    return fingerprint({"task": task.digest, "agent": agent_version, "seed": seed})
