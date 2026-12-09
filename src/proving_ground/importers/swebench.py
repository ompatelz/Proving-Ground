"""Pinned local SWE-bench JSON/JSONL importer.

Schema verified against the primary sources (see docs/IMPORTERS.md): the Hugging Face dataset
card for princeton-nlp/SWE-bench_Lite and `SWEbenchInstance` in github.com/SWE-bench/SWE-bench
(`swebench/types.py`): 12 string fields; FAIL_TO_PASS / PASS_TO_PASS are JSON-encoded list
strings in the published data and the upstream harness also accepts already-decoded lists.
The importer reads local bytes only. It never clones, fetches, applies patches or runs tests.
"""

from pathlib import Path
from typing import Any

from proving_ground.importers._common import (
    TASK_ID,
    TASK_SCHEMA,
    ImportError_,
    ReadLimits,
    SelectionSpec,
    SourceInfo,
    TaskLimits,
    build_suite,
    check_commit,
    check_created_at,
    check_patch_paths,
    check_str_list,
    check_text,
    parse_json,
    read_records,
    select,
)
from proving_ground.importers.suite import verify_suite

SWEBENCH_FIELDS = (
    "repo",
    "instance_id",
    "base_commit",
    "patch",
    "test_patch",
    "problem_statement",
    "hints_text",
    "created_at",
    "version",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
    "environment_setup_commit",
)
MAX_PATCH_CHARS = 2_000_000


def _tests(value: Any, what: str) -> tuple[list[str], str]:
    """Return (decoded list, source representation) for a JSON-string-or-list field."""
    if isinstance(value, str):
        decoded = parse_json(value.encode("utf-8"))
        if not isinstance(decoded, list):
            raise ImportError_(f"{what} string must decode to a JSON list")
        return check_str_list(decoded, what, allow_empty=what == "PASS_TO_PASS"), "json_string"
    if isinstance(value, list):
        return check_str_list(value, what, allow_empty=what == "PASS_TO_PASS"), "list"
    raise ImportError_(f"{what} must be a JSON-encoded list string or a list")


def normalize_record(
    rec: Any, limits: TaskLimits, extra_fields: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Validate one raw SWE-bench record and return a `pg-suite-task/1` dict."""
    if not isinstance(rec, dict):
        raise ImportError_("record must be an object")
    missing = [f for f in SWEBENCH_FIELDS if f not in rec]
    unknown = sorted(set(rec) - set(SWEBENCH_FIELDS) - set(extra_fields))
    if missing or unknown:
        raise ImportError_(f"fields differ from schema: missing={missing} unknown={unknown}")
    tid = rec["instance_id"]
    if not isinstance(tid, str) or not TASK_ID.fullmatch(tid):
        raise ImportError_("instance_id is not a safe identifier")
    repo = check_text(rec["repo"], "repo", max_chars=201)
    if repo.count("/") != 1 or any(c in repo for c in " \\:"):
        raise ImportError_("repo must look like owner/name")
    f2p, f2p_repr = _tests(rec["FAIL_TO_PASS"], "FAIL_TO_PASS")
    p2p, p2p_repr = _tests(rec["PASS_TO_PASS"], "PASS_TO_PASS")
    if set(f2p) & set(p2p):
        raise ImportError_("FAIL_TO_PASS and PASS_TO_PASS overlap")
    patch = check_text(rec["patch"], "patch", max_chars=MAX_PATCH_CHARS)
    test_patch = check_text(rec["test_patch"], "test_patch", max_chars=MAX_PATCH_CHARS)
    check_patch_paths(patch, "patch")
    check_patch_paths(test_patch, "test_patch")
    extra: dict[str, Any] = {}
    for name in extra_fields:
        if name in rec:
            v = rec[name]
            if v is not None and not isinstance(v, str | int | float | bool):
                raise ImportError_(f"extra field {name} must be a scalar")
            extra[name] = v
    return {
        "schema": TASK_SCHEMA,
        "task_id": tid,
        "source_kind": "swebench",
        "repo": repo,
        "base_commit": check_commit(rec["base_commit"], "base_commit"),
        "issue_text": check_text(rec["problem_statement"], "problem_statement", max_chars=500_000),
        "hints_text": check_text(
            rec["hints_text"], "hints_text", max_chars=1_000_000, allow_empty=True
        ),
        "created_at": check_created_at(rec["created_at"], "created_at"),
        "environment": {
            "setup_commit": check_commit(
                rec["environment_setup_commit"], "environment_setup_commit"
            ),
            "version": check_text(rec["version"], "version", max_chars=32),
            "image": None,
            "setup_steps": [],
            "image_status": "unresolved_harness_must_pin_digest",
        },
        "scoring": {
            "kind": "fail_to_pass_pass_to_pass",
            "fail_to_pass": f2p,
            "pass_to_pass": p2p,
            "source_representation": {"FAIL_TO_PASS": f2p_repr, "PASS_TO_PASS": p2p_repr},
            "test_patch": test_patch,
            "test_files": {},
            "command": None,
            "trust": "dataset_input_unverified_not_a_scorer",
        },
        "controls": {"gold_patch": patch},  # F5 harness control only; never agent-visible
        "limits": {
            "timeout_s": limits.timeout_s,
            "cpu_count": limits.cpu_count,
            "memory_mb": limits.memory_mb,
            "pids": limits.pids,
            "max_cost_usd": limits.max_cost_usd,
            "max_tokens": limits.max_tokens,
        },
        "tags": [str(rec["repo"])],
        "extra": extra,
    }


def import_swebench(
    source_file: Path | bytes,
    *,
    suite_id: str,
    suite_version: str,
    source: SourceInfo,
    limits: TaskLimits,
    selection: SelectionSpec | None = None,
    fmt: str | None = None,
    on_invalid: str = "error",
    allow_unreviewed_terms: bool = False,
    extra_fields: tuple[str, ...] = (),
    read_limits: ReadLimits | None = None,
) -> dict[str, Any]:
    """Import a local SWE-bench file into an immutable, hashed `pg-suite/1` dict.

    on_invalid: "error" (default) raises on the first bad record; "exclude" records it under
    `provenance.selection.excluded` with reason `invalid_record`. Duplicate instance_ids always
    raise. Terms status "unreviewed" is rejected unless allow_unreviewed_terms=True (local
    experimentation only; the status is still recorded in provenance).
    """
    if on_invalid not in ("error", "exclude"):
        raise ImportError_("on_invalid must be 'error' or 'exclude'")
    if source.terms_review.status == "unreviewed" and not allow_unreviewed_terms:
        raise ImportError_(
            "dataset terms are unreviewed; review them or pass allow_unreviewed_terms"
        )
    spec = selection or SelectionSpec()
    raw, records = read_records(source_file, fmt, read_limits or ReadLimits())
    valid: dict[str, dict[str, Any]] = {}
    invalid: dict[str, str] = {}
    all_ids: list[str] = []
    seen: set[str] = set()
    for i, rec in enumerate(records):
        raw_id = rec.get("instance_id") if isinstance(rec, dict) else None
        label = raw_id if isinstance(raw_id, str) and TASK_ID.fullmatch(raw_id) else f"<record {i}>"
        if label in seen:
            raise ImportError_(f"duplicate task id {label!r}")
        seen.add(label)
        all_ids.append(label)
        try:
            valid[label] = normalize_record(rec, limits, extra_fields)
        except ImportError_ as exc:
            if on_invalid == "error":
                raise ImportError_(f"record {i} ({label}): {exc}") from exc
            invalid[label] = str(exc)
    included, excluded = select(sorted(valid), spec, invalid, sorted(all_ids))
    suite = build_suite(
        kind="swebench",
        suite_id=suite_id,
        suite_version=suite_version,
        source=source,
        raw=raw,
        n_records=len(records),
        spec=spec,
        tasks=[valid[t] for t in included],
        excluded=excluded,
        ignored_fields=[],
        extra_provenance={
            "schema_fields": list(SWEBENCH_FIELDS),
            "extra_fields": list(extra_fields),
        },
    )
    verify_suite(suite)  # importer output must satisfy the same contract loaders enforce
    return suite


def decode_tests_field(value: str | list[str]) -> list[str]:
    """Public helper: decode a FAIL_TO_PASS / PASS_TO_PASS value in either representation."""
    return _tests(value, "FAIL_TO_PASS")[0]


__all__ = ["SWEBENCH_FIELDS", "decode_tests_field", "import_swebench", "normalize_record"]
