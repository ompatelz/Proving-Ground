"""Suite verification, (de)serialisation and the agent-visible projection."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from proving_ground.contracts import fingerprint
from proving_ground.importers._common import (
    SUITE_SCHEMA,
    TASK_SCHEMA,
    ImportError_,
    ReadLimits,
    parse_json,
    read_bounded,
)


def verify_suite(suite: Mapping[str, Any]) -> None:
    """Raise ImportError_ unless the suite is structurally intact and both hashes recompute.

    Any edit to tasks, selection, source metadata or provenance changes suite_hash; edits to task
    content also change tasks_hash. Includes id/selection consistency checks.
    """
    if suite.get("schema") != SUITE_SCHEMA:
        raise ImportError_(f"unsupported suite schema {suite.get('schema')!r}")
    body = {k: v for k, v in suite.items() if k not in ("tasks_hash", "suite_hash")}
    try:
        tasks_hash, suite_hash = fingerprint(body["tasks"]), fingerprint(body)
        ids = [t["task_id"] for t in body["tasks"]]
        sel = body["provenance"]["selection"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ImportError_(f"malformed suite: {exc!r}") from exc
    if suite.get("tasks_hash") != tasks_hash or suite.get("suite_hash") != suite_hash:
        raise ImportError_("suite hash mismatch: content was modified after import")
    if ids != sorted(set(ids)) or ids != sel["included_ids"]:
        raise ImportError_("task ids are not unique/sorted or differ from included_ids")
    if set(ids) & {e["task_id"] for e in sel["excluded"]}:
        raise ImportError_("a task is both included and excluded")
    if any(t.get("schema") != TASK_SCHEMA for t in body["tasks"]):
        raise ImportError_("unsupported task schema")


def dump_suite(suite: Mapping[str, Any]) -> str:
    verify_suite(suite)
    return json.dumps(suite, indent=2, sort_keys=True, allow_nan=False) + "\n"


def load_suite(source: Path | bytes, limits: ReadLimits | None = None) -> dict[str, Any]:
    """Load a previously exported suite and verify its hashes (bounded, duplicate-key safe)."""
    suite = parse_json(read_bounded(source, limits or ReadLimits()))
    if not isinstance(suite, dict):
        raise ImportError_("suite must be a JSON object")
    verify_suite(suite)
    return suite


def agent_view(task: Mapping[str, Any]) -> dict[str, Any]:
    """The only task fields an agent may see: never gold patches, tests, scorer or hints."""
    return {k: task[k] for k in ("task_id", "repo", "base_commit", "issue_text")}
