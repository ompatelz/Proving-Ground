"""Strict version-one manifests for trusted, inline synthetic tasks."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from proving_ground.contracts import Task

MAX_MANIFEST_BYTES = 1_000_000


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def load_task(path: Path) -> Task:
    # Read one bounded buffer, including for files that grow after stat().
    with path.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    return loads_task(raw)


def loads_task(source: bytes | str) -> Task:
    raw = source.encode("utf-8") if isinstance(source, str) else source
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("Manifest exceeds 1 MB limit")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    except RecursionError as exc:  # Hostile nesting must be a validation error, not a crash.
        raise ValueError("Manifest nesting is too deep") from exc
    if not isinstance(data, dict) or set(data) != {"schema_version", "task"}:
        raise ValueError("Manifest requires exactly schema_version and task")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("Unsupported manifest schema_version")
    spec = data["task"]
    fields = {"task_id", "suite_version", "files", "writable_paths", "scorer"}
    if not isinstance(spec, dict) or not fields <= set(spec) <= fields | {"issue"}:
        raise ValueError("Task fields do not match version-one schema")
    for key in ("task_id", "suite_version", "scorer"):
        if not isinstance(spec[key], str) or not spec[key].strip():
            raise ValueError(f"{key} must be a nonempty string")
    for key in ("task_id", "suite_version"):
        if spec[key] != spec[key].strip():
            raise ValueError(f"{key} must not have leading or trailing whitespace")
    files = spec["files"]
    if not isinstance(files, dict) or not files:
        raise ValueError("files must be a nonempty path-to-text object")
    if not all(isinstance(value, str) for value in files.values()):
        raise ValueError("File contents must be strings")
    for text in (*files.values(), spec["scorer"]):
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Text must be valid Unicode (no lone surrogates)") from exc
    issue = spec.get("issue", "")
    if not isinstance(issue, str) or len(issue) > 20_000:
        raise ValueError("issue must be a string of at most 20000 characters")
    try:
        issue.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Text must be valid Unicode (no lone surrogates)") from exc
    writable = spec["writable_paths"]
    if not isinstance(writable, list) or not all(isinstance(p, str) for p in writable):
        raise ValueError("writable_paths must be a list of strings")
    if len(writable) != len(set(writable)):
        raise ValueError("Duplicate writable path")
    return Task(
        task_id=spec["task_id"],
        suite_version=spec["suite_version"],
        files=tuple(sorted(files.items())),
        writable_paths=tuple(sorted(writable)),
        scorer=spec["scorer"],
        issue=issue,
    )


def dump_task(task: Task) -> str:
    spec = asdict(task)
    spec["files"] = dict(sorted(task.files))
    spec["writable_paths"] = sorted(task.writable_paths)
    if not task.issue:
        del spec["issue"]  # keep exported v1 manifests byte-identical for issue-less tasks
    return json.dumps({"schema_version": 1, "task": spec}, indent=2, allow_nan=False) + "\n"
