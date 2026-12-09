"""Custom coding-task suite importer (`pg-custom-suite/1` input -> `pg-suite/1`).

The setup steps and scoring command in a custom suite are *author-supplied executable content*.
This importer validates and records them but never runs them; a trusted harness must bind and
execute them in a sandbox. Repositories are named, never cloned or fetched.
"""

from pathlib import Path
from typing import Any

from proving_ground.contracts import validate_path
from proving_ground.importers._common import (
    IMAGE_DIGEST,
    REPO,
    TASK_ID,
    TASK_SCHEMA,
    ImportError_,
    ReadLimits,
    SelectionSpec,
    SourceInfo,
    TaskLimits,
    build_suite,
    check_commit,
    check_patch_paths,
    check_str_list,
    check_text,
    read_records,
    select,
)
from proving_ground.importers.suite import verify_suite

CUSTOM_SCHEMA = "pg-custom-suite/1"
TASK_KEYS = {"task_id", "repo", "base_commit", "issue_text", "environment", "scoring", "tags"}
OPTIONAL_TASK_KEYS = {"gold_patch"}
MAX_FILES, MAX_FILE_CHARS, MAX_STEPS = 200, 500_000, 50


def normalize_task(rec: Any, limits: TaskLimits) -> dict[str, Any]:
    if not isinstance(rec, dict):
        raise ImportError_("task must be an object")
    missing = sorted(TASK_KEYS - set(rec))
    unknown = sorted(set(rec) - TASK_KEYS - OPTIONAL_TASK_KEYS)
    if missing or unknown:
        raise ImportError_(f"task fields differ from schema: missing={missing} unknown={unknown}")
    tid = rec["task_id"]
    if not isinstance(tid, str) or not TASK_ID.fullmatch(tid):
        raise ImportError_("task_id is not a safe identifier")
    if not isinstance(rec["repo"], str) or not REPO.fullmatch(rec["repo"]):
        raise ImportError_("repo must look like owner/name")
    env, sc = rec["environment"], rec["scoring"]
    if not isinstance(env, dict) or set(env) != {"image", "setup_steps"}:
        raise ImportError_("environment needs exactly image and setup_steps")
    if not isinstance(env["image"], str) or not IMAGE_DIGEST.fullmatch(env["image"]):
        raise ImportError_("environment.image must be pinned by digest (name@sha256:<64 hex>)")
    steps = check_str_list(env["setup_steps"], "setup_steps", max_items=MAX_STEPS,
                           max_chars=2000, allow_empty=True)  # fmt: skip
    if not isinstance(sc, dict) or set(sc) != {
        "command",
        "fail_to_pass",
        "pass_to_pass",
        "test_files",
    }:
        raise ImportError_("scoring needs exactly command, fail_to_pass, pass_to_pass, test_files")
    f2p = check_str_list(sc["fail_to_pass"], "fail_to_pass")
    p2p = check_str_list(sc["pass_to_pass"], "pass_to_pass", allow_empty=True)
    if set(f2p) & set(p2p):
        raise ImportError_("fail_to_pass and pass_to_pass overlap")
    files = sc["test_files"]
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ImportError_("test_files must be an object of at most 200 files")
    for path, text in files.items():
        try:
            validate_path(path)
        except ValueError as exc:
            raise ImportError_(f"unsafe test file path {path!r}") from exc
        check_text(text, f"test file {path}", max_chars=MAX_FILE_CHARS, allow_empty=True)
    controls: dict[str, Any] = {}
    if "gold_patch" in rec:
        gold = check_text(rec["gold_patch"], "gold_patch", max_chars=2_000_000)
        check_patch_paths(gold, "gold_patch")
        controls["gold_patch"] = gold
    tags = check_str_list(rec["tags"], "tags", max_items=50, max_chars=64, allow_empty=True)
    return {
        "schema": TASK_SCHEMA, "task_id": tid, "source_kind": "custom", "repo": rec["repo"],
        "base_commit": check_commit(rec["base_commit"], "base_commit"),
        "issue_text": check_text(rec["issue_text"], "issue_text", max_chars=500_000),
        "hints_text": "", "created_at": None,
        "environment": {"setup_commit": None, "version": None, "image": env["image"],
                        "setup_steps": steps, "image_status": "pinned_digest"},
        "scoring": {
            "kind": "fail_to_pass_pass_to_pass", "fail_to_pass": f2p, "pass_to_pass": p2p,
            "source_representation": {"FAIL_TO_PASS": "list", "PASS_TO_PASS": "list"},
            "test_patch": None, "test_files": dict(sorted(files.items())),
            "command": check_text(sc["command"], "scoring.command", max_chars=4000),
            "trust": "author_supplied_unexecuted",
        },
        "controls": controls,
        "limits": {"timeout_s": limits.timeout_s, "cpu_count": limits.cpu_count,
                   "memory_mb": limits.memory_mb, "pids": limits.pids,
                   "max_cost_usd": limits.max_cost_usd, "max_tokens": limits.max_tokens},
        "tags": sorted(tags), "extra": {},
    }  # fmt: skip


def import_custom_suite(
    source_file: Path | bytes,
    *,
    suite_id: str,
    suite_version: str,
    source: SourceInfo,
    limits: TaskLimits,
    selection: SelectionSpec | None = None,
    on_invalid: str = "error",
    allow_unreviewed_terms: bool = False,
    read_limits: ReadLimits | None = None,
) -> dict[str, Any]:
    """Import a local `pg-custom-suite/1` JSON file ({"schema", "tasks": [...]}). Same selection,
    exclusion, provenance and hashing semantics as import_swebench."""
    if on_invalid not in ("error", "exclude"):
        raise ImportError_("on_invalid must be 'error' or 'exclude'")
    if source.terms_review.status == "unreviewed" and not allow_unreviewed_terms:
        raise ImportError_("suite terms are unreviewed; review them or pass allow_unreviewed_terms")
    spec = selection or SelectionSpec()
    raw, top = read_records(source_file, "json_object", read_limits or ReadLimits())
    if (
        not isinstance(top, dict)
        or set(top) != {"schema", "tasks"}
        or top["schema"] != CUSTOM_SCHEMA
    ):
        raise ImportError_(
            f"custom suite must be an object with schema={CUSTOM_SCHEMA!r} and tasks"
        )
    records = top["tasks"]
    if not isinstance(records, list):
        raise ImportError_("tasks must be an array")
    valid: dict[str, dict[str, Any]] = {}
    invalid: dict[str, str] = {}
    all_ids: list[str] = []
    seen: set[str] = set()
    for i, rec in enumerate(records):
        raw_id = rec.get("task_id") if isinstance(rec, dict) else None
        label = raw_id if isinstance(raw_id, str) and TASK_ID.fullmatch(raw_id) else f"<record {i}>"
        if label in seen:
            raise ImportError_(f"duplicate task id {label!r}")
        seen.add(label)
        all_ids.append(label)
        try:
            valid[label] = normalize_task(rec, limits)
        except ImportError_ as exc:
            if on_invalid == "error":
                raise ImportError_(f"task {i} ({label}): {exc}") from exc
            invalid[label] = str(exc)
    included, excluded = select(sorted(valid), spec, invalid, sorted(all_ids))
    suite = build_suite(
        kind="custom",
        suite_id=suite_id,
        suite_version=suite_version,
        source=source,
        raw=raw,
        n_records=len(records),
        spec=spec,
        tasks=[valid[t] for t in included],
        excluded=excluded,
        ignored_fields=[],
        extra_provenance={"input_schema": CUSTOM_SCHEMA},
    )
    verify_suite(suite)  # importer output must satisfy the contract loaders enforce
    return suite
