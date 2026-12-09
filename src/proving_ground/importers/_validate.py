"""Strict structural validation of a normalized `pg-suite/1` dict.

A matching hash only proves internal consistency; anyone can recompute it after editing. So the
structure is validated independently of the hashes, with the same limits the importers apply.
"""

import re
from collections.abc import Mapping
from typing import Any

from proving_ground.contracts import validate_path
from proving_ground.importers._common import (
    IMAGE_DIGEST,
    IMPORTER_VERSION,
    REPO,
    SLUG,
    SUITE_SCHEMA,
    TASK_ID,
    TASK_SCHEMA,
    ImportError_,
    SourceInfo,
    TaskLimits,
    TermsReview,
    check_commit,
    check_created_at,
    check_patch_paths,
    check_str_list,
    check_text,
)

MAX_TASKS = 100_000
MAX_BYTES = 1 << 40
SUITE_KEYS = {
    "schema",
    "importer_version",
    "kind",
    "suite_id",
    "suite_version",
    "provenance",
    "tasks",
    "tasks_hash",
    "suite_hash",
}
SOURCE_KEYS = {
    "name",
    "revision",
    "acquired_on",
    "uri",
    "split",
    "license",
    "expected_sha256",
    "terms_review",
    "sha256",
    "bytes",
    "record_count",
}
TERMS_KEYS = {"status", "note", "reviewer", "reviewed_on"}
SELECTION_KEYS = {"method", "seed", "sample_size", "include_ids", "included_ids", "excluded"}
TASK_KEYS = {
    "schema",
    "task_id",
    "source_kind",
    "repo",
    "base_commit",
    "issue_text",
    "hints_text",
    "created_at",
    "environment",
    "scoring",
    "controls",
    "limits",
    "tags",
    "extra",
}
ENV_KEYS = {"setup_commit", "version", "image", "setup_steps", "image_status"}
SCORING_KEYS = {
    "kind",
    "fail_to_pass",
    "pass_to_pass",
    "source_representation",
    "test_patch",
    "test_files",
    "command",
    "trust",
}
LIMIT_KEYS = {"timeout_s", "cpu_count", "memory_mb", "pids", "max_cost_usd", "max_tokens"}
EXCLUSION_REASONS = (
    "invalid_record",
    "not_in_include_list",
    "explicit_exclusion",
    "not_selected_by_seeded_sample",
)
HEX64 = re.compile(r"^[0-9a-f]{64}$")
RECORD_LABEL = re.compile(r"^<record [0-9]+>$")


def _obj(v: Any, keys: set[str], what: str) -> Mapping[str, Any]:
    if not isinstance(v, Mapping) or not all(isinstance(k, str) for k in v):
        raise ImportError_(f"{what} must be an object")
    if set(v) != keys:
        raise ImportError_(
            f"{what} fields differ from schema: missing={sorted(keys - set(v))} "
            f"unknown={sorted(set(v) - keys)}"
        )
    return v


def _int(v: Any, what: str, lo: int = 0, hi: int | None = None) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < lo or (hi is not None and v > hi):
        raise ImportError_(f"{what} must be an integer >= {lo}")
    return int(v)


def _eq(v: Any, expected: Any, what: str) -> None:
    if v != expected or type(v) is not type(expected):
        raise ImportError_(f"{what} must be {expected!r}")


def _optional_text(v: Any, what: str) -> None:
    if v is not None:
        check_text(v, what, max_chars=2000)


def _id_label(v: Any, what: str) -> str:
    if not isinstance(v, str) or not (TASK_ID.fullmatch(v) or RECORD_LABEL.fullmatch(v)):
        raise ImportError_(f"{what} is not a valid task id")
    return v


def validate_task(task: Any, kind: str, extra_fields: list[str]) -> None:
    t = _obj(task, TASK_KEYS, "task")
    _eq(t["schema"], TASK_SCHEMA, "task.schema")
    _eq(t["source_kind"], kind, "task.source_kind")
    if not isinstance(t["task_id"], str) or not TASK_ID.fullmatch(t["task_id"]):
        raise ImportError_("task_id is not a safe identifier")
    if not isinstance(t["repo"], str) or not REPO.fullmatch(t["repo"]):
        raise ImportError_("repo must look like owner/name")
    check_commit(t["base_commit"], "base_commit")
    check_text(t["issue_text"], "issue_text", max_chars=500_000)
    check_text(t["hints_text"], "hints_text", max_chars=1_000_000, allow_empty=True)
    env = _obj(t["environment"], ENV_KEYS, "environment")
    sc = _obj(t["scoring"], SCORING_KEYS, "scoring")
    ctl = t["controls"]
    if not isinstance(ctl, Mapping) or not set(ctl) <= {"gold_patch"}:
        raise ImportError_("controls may only contain gold_patch")
    if "gold_patch" in ctl:
        check_text(ctl["gold_patch"], "gold_patch", max_chars=2_000_000)
        check_patch_paths(ctl["gold_patch"], "gold_patch")
    _eq(sc["kind"], "fail_to_pass_pass_to_pass", "scoring.kind")
    f2p = check_str_list(sc["fail_to_pass"], "fail_to_pass")
    p2p = check_str_list(sc["pass_to_pass"], "pass_to_pass", allow_empty=True)
    if set(f2p) & set(p2p):
        raise ImportError_("fail_to_pass and pass_to_pass overlap")
    rep = _obj(
        sc["source_representation"], {"FAIL_TO_PASS", "PASS_TO_PASS"}, "source_representation"
    )
    if any(v not in ("json_string", "list") for v in rep.values()):
        raise ImportError_("source_representation values must be 'json_string' or 'list'")
    if not isinstance(sc["test_files"], Mapping) or len(sc["test_files"]) > 200:
        raise ImportError_("test_files must be an object of at most 200 files")
    for path, text in sc["test_files"].items():
        try:
            validate_path(path)
        except (ValueError, TypeError) as exc:
            raise ImportError_(f"unsafe test file path {path!r}") from exc
        check_text(text, f"test file {path}", max_chars=500_000, allow_empty=True)
    if kind == "swebench":
        check_created_at(t["created_at"], "created_at")
        if not ctl:
            raise ImportError_("swebench tasks need controls.gold_patch")
        check_commit(env["setup_commit"], "environment.setup_commit")
        check_text(env["version"], "environment.version", max_chars=32)
        if env["image"] is not None or env["setup_steps"] != []:
            raise ImportError_("swebench environment must have image=null and no setup_steps")
        _eq(env["image_status"], "unresolved_harness_must_pin_digest", "environment.image_status")
        check_text(sc["test_patch"], "test_patch", max_chars=2_000_000)
        check_patch_paths(sc["test_patch"], "test_patch")
        if sc["test_files"] != {} or sc["command"] is not None:
            raise ImportError_("swebench scoring must have no test_files or command")
        _eq(sc["trust"], "dataset_input_unverified_not_a_scorer", "scoring.trust")
        extra = t["extra"]
        if not isinstance(extra, Mapping) or not set(extra) <= set(extra_fields):
            raise ImportError_("extra keys must be declared in provenance.extra_fields")
        for k, v in extra.items():
            if v is not None and not isinstance(v, str | int | float | bool):
                raise ImportError_(f"extra field {k} must be a scalar")
            if isinstance(v, float) and v != v:
                raise ImportError_(f"extra field {k} must be finite")
    else:
        if t["created_at"] is not None or t["hints_text"] != "" or t["extra"] != {}:
            raise ImportError_("custom tasks have no created_at, hints_text or extra")
        if env["setup_commit"] is not None or env["version"] is not None:
            raise ImportError_("custom environment has no setup_commit or version")
        if not isinstance(env["image"], str) or not IMAGE_DIGEST.fullmatch(env["image"]):
            raise ImportError_("environment.image must be pinned by digest")
        check_str_list(
            env["setup_steps"], "setup_steps", max_items=50, max_chars=2000, allow_empty=True
        )
        _eq(env["image_status"], "pinned_digest", "environment.image_status")
        if sc["test_patch"] is not None:
            raise ImportError_("custom scoring has no test_patch")
        check_text(sc["command"], "scoring.command", max_chars=4000)
        _eq(sc["trust"], "author_supplied_unexecuted", "scoring.trust")
        if any(v != "list" for v in rep.values()):
            raise ImportError_("custom source_representation must be 'list'")
    lim = _obj(t["limits"], LIMIT_KEYS, "limits")
    TaskLimits(**lim)  # raises ImportError_ for non-positive, non-finite or mistyped values
    check_str_list(t["tags"], "tags", max_items=50, max_chars=200, allow_empty=True)


def validate_suite_structure(suite: Any) -> None:
    s = _obj(suite, SUITE_KEYS, "suite")
    _eq(s["schema"], SUITE_SCHEMA, "schema")
    _eq(s["importer_version"], IMPORTER_VERSION, "importer_version")
    kind = s["kind"]
    if kind not in ("swebench", "custom"):
        raise ImportError_("kind must be 'swebench' or 'custom'")
    for k in ("suite_id", "suite_version"):
        if not isinstance(s[k], str) or not SLUG.fullmatch(s[k]):
            raise ImportError_(f"{k} must match {SLUG.pattern}")
    for k in ("tasks_hash", "suite_hash"):
        if not isinstance(s[k], str) or not HEX64.fullmatch(s[k]):
            raise ImportError_(f"{k} must be 64 lowercase hex characters")
    tasks = s["tasks"]
    if not isinstance(tasks, list) or not 0 < len(tasks) <= MAX_TASKS:
        raise ImportError_(f"tasks must be a non-empty list of at most {MAX_TASKS}")
    prov_keys = {"source", "selection", "ignored_fields"} | (
        {"schema_fields", "extra_fields"} if kind == "swebench" else {"input_schema"}
    )
    prov = _obj(s["provenance"], prov_keys, "provenance")
    extra_fields: list[str] = []
    if kind == "swebench":
        extra_fields = check_str_list(
            prov["extra_fields"], "extra_fields", max_items=50, max_chars=64, allow_empty=True
        )
        check_str_list(prov["schema_fields"], "schema_fields", max_items=50, max_chars=64)
    else:
        _eq(prov["input_schema"], "pg-custom-suite/1", "input_schema")
    check_str_list(
        prov["ignored_fields"], "ignored_fields", max_items=100, max_chars=64, allow_empty=True
    )
    # source
    src = _obj(prov["source"], SOURCE_KEYS, "provenance.source")
    terms = _obj(src["terms_review"], TERMS_KEYS, "terms_review")
    try:
        TermsReview(**terms)
        SourceInfo(
            **{
                k: v
                for k, v in src.items()
                if k not in ("sha256", "bytes", "record_count", "terms_review")
            },
            terms_review=TermsReview(**terms),
        )
    except TypeError as exc:
        raise ImportError_(f"source metadata has wrong types: {exc}") from exc
    if not isinstance(src["sha256"], str) or not HEX64.fullmatch(src["sha256"]):
        raise ImportError_("source.sha256 must be 64 lowercase hex characters")
    _int(src["bytes"], "source.bytes", 0, MAX_BYTES)
    n_records = _int(src["record_count"], "source.record_count", len(tasks))
    # selection
    sel = _obj(prov["selection"], SELECTION_KEYS, "provenance.selection")
    _int(sel["seed"], "selection.seed", -(1 << 63), 1 << 63)
    sample = sel["sample_size"]
    if sample is not None:
        _int(sample, "selection.sample_size", 1)
    if sel["method"] != ("seeded_sample" if sample is not None else "all_remaining"):
        raise ImportError_("selection.method is inconsistent with sample_size")
    include = sel["include_ids"]
    if include is not None:
        include = check_str_list(include, "include_ids", max_items=MAX_TASKS, max_chars=200)
    ids = [_id_label(t.get("task_id") if isinstance(t, Mapping) else None, "task") for t in tasks]
    if ids != sorted(set(ids)) or ids != sel["included_ids"]:
        raise ImportError_("task ids are not unique/sorted or differ from included_ids")
    if sample is not None and len(ids) > sample:
        raise ImportError_("more tasks included than sample_size")
    if include is not None and not set(ids) <= set(include):
        raise ImportError_("an included task is not in include_ids")
    excluded = sel["excluded"]
    if not isinstance(excluded, list) or len(excluded) > MAX_TASKS:
        raise ImportError_("selection.excluded must be a list")
    ex_ids: list[str] = []
    for e in excluded:
        e = _obj(e, {"task_id", "reason", "detail"}, "exclusion")
        ex_ids.append(_id_label(e["task_id"], "excluded"))
        if e["reason"] not in EXCLUSION_REASONS:
            raise ImportError_(f"unknown exclusion reason {e['reason']!r}")
        if not isinstance(e["detail"], str) or len(e["detail"]) > 10_000:
            raise ImportError_("exclusion detail must be a bounded string")
        if e["reason"] == "not_selected_by_seeded_sample" and sample is None:
            raise ImportError_("seeded-sample exclusion without a sample_size")
        if e["reason"] == "not_in_include_list" and (include is None or e["task_id"] in include):
            raise ImportError_("not_in_include_list exclusion inconsistent with include_ids")
        if e["reason"] == "explicit_exclusion" and not e["detail"].strip():
            raise ImportError_("explicit exclusions need a rationale")
    if ex_ids != sorted(set(ex_ids)):
        raise ImportError_("excluded ids are not unique and sorted")
    if set(ex_ids) & set(ids):
        raise ImportError_("a task is both included and excluded")
    if len(ids) + len(ex_ids) != n_records:
        raise ImportError_("included + excluded does not equal source.record_count")
    for t in tasks:
        validate_task(t, kind, extra_fields)
