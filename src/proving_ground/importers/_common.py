"""Shared, pure helpers: bounded parsing, validation, seeded selection, canonical hashing.

Nothing here executes code, touches the network or runs git: importers only read local bytes.
"""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from proving_ground.contracts import fingerprint, validate_path

SUITE_SCHEMA = "pg-suite/1"
TASK_SCHEMA = "pg-suite-task/1"
IMPORTER_VERSION = "pg-importers/1"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
IMAGE_DIGEST = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64}$")
TERMS_STATUSES = ("reviewed_permitted", "reviewed_restricted", "unreviewed")


class ImportError_(ValueError):
    """Invalid or unsafe importer input (named to avoid shadowing the builtin ImportError)."""


@dataclass(frozen=True)
class ReadLimits:
    max_bytes: int = 128 * 1024 * 1024
    max_records: int = 100_000
    max_record_bytes: int = 8 * 1024 * 1024


@dataclass(frozen=True)
class TermsReview:
    """Human terms/licence review of the dataset itself. Importer records it, never decides it."""

    status: str
    note: str
    reviewer: str | None = None
    reviewed_on: str | None = None

    def __post_init__(self) -> None:
        if self.status not in TERMS_STATUSES:
            raise ImportError_(f"terms_review.status must be one of {TERMS_STATUSES}")
        if not self.note.strip():
            raise ImportError_("terms_review.note must explain the review (or why none exists)")
        if self.status != "unreviewed" and not (self.reviewer and self.reviewed_on):
            raise ImportError_("a reviewed status needs reviewer and reviewed_on")
        if self.reviewed_on is not None:
            _check_date(self.reviewed_on, "terms_review.reviewed_on")


@dataclass(frozen=True)
class SourceInfo:
    """Provenance supplied by the operator; the file hash and size are measured, not trusted."""

    name: str
    revision: str  # e.g. a dataset commit SHA or release tag; never "latest"
    acquired_on: str  # YYYY-MM-DD
    terms_review: TermsReview
    uri: str | None = None  # informational only; never fetched
    split: str | None = None
    license: str | None = None
    expected_sha256: str | None = None  # pin: import fails if the bytes differ

    def __post_init__(self) -> None:
        for name in ("name", "revision"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip() or v != v.strip() or len(v) > 200:
                raise ImportError_(f"source.{name} must be a trimmed non-empty string")
        if self.revision.lower() in ("latest", "main", "master", "head"):
            raise ImportError_("source.revision must pin an immutable revision, not a moving ref")
        _check_date(self.acquired_on, "source.acquired_on")
        if self.expected_sha256 is not None and not re.fullmatch(
            r"[0-9a-f]{64}", self.expected_sha256
        ):
            raise ImportError_("expected_sha256 must be 64 lowercase hex characters")


@dataclass(frozen=True)
class TaskLimits:
    """Per-task resource policy (F2). Required: the importer invents no numbers."""

    timeout_s: int
    cpu_count: int
    memory_mb: int
    pids: int
    max_cost_usd: float
    max_tokens: int

    def __post_init__(self) -> None:
        for k, v in asdict(self).items():
            if isinstance(v, bool) or not isinstance(v, int | float) or not v > 0 or v != v:
                raise ImportError_(f"limits.{k} must be a positive finite number")
            if k != "max_cost_usd" and not isinstance(v, int):
                raise ImportError_(f"limits.{k} must be an integer")
            if v == float("inf"):
                raise ImportError_(f"limits.{k} must be finite")


@dataclass(frozen=True)
class SelectionSpec:
    """include_ids: explicit allow-list; exclusions: id -> rationale; sample_size+seed: seeded
    deterministic subset of what remains (None = keep all)."""

    seed: int = 0
    sample_size: int | None = None
    include_ids: tuple[str, ...] | None = None
    exclusions: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ImportError_("seed must be an integer")
        if self.sample_size is not None and (
            isinstance(self.sample_size, bool)
            or not isinstance(self.sample_size, int)
            or self.sample_size < 1
        ):
            raise ImportError_("sample_size must be a positive integer")
        for tid, why in self.exclusions.items():
            if not isinstance(why, str) or not why.strip():
                raise ImportError_(f"exclusion for {tid!r} needs a rationale")


def _check_date(value: str, what: str) -> None:
    try:
        ok = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        ok = False
    if not ok:
        raise ImportError_(f"{what} must be a calendar date YYYY-MM-DD")


def check_text(value: Any, what: str, *, max_chars: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ImportError_(f"{what} must be a string")
    if not value.strip() and not allow_empty:
        raise ImportError_(f"{what} must not be empty")
    if len(value) > max_chars:
        raise ImportError_(f"{what} exceeds {max_chars} characters")
    if "\x00" in value:
        raise ImportError_(f"{what} contains NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ImportError_(f"{what} is not valid Unicode (lone surrogate)") from exc
    return value


def check_str_list(
    value: Any,
    what: str,
    *,
    max_items: int = 50_000,
    max_chars: int = 10_000,
    allow_empty: bool = False,
) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ImportError_(f"{what} must be a list of strings")
    if not value and not allow_empty:
        raise ImportError_(f"{what} must not be empty")
    if len(value) > max_items:
        raise ImportError_(f"{what} has more than {max_items} entries")
    out = [check_text(x, f"{what} entry", max_chars=max_chars) for x in value]
    if len(set(out)) != len(out):
        raise ImportError_(f"{what} has duplicate entries")
    return out


def check_commit(value: Any, what: str) -> str:
    if not isinstance(value, str) or not HEX40.fullmatch(value):
        raise ImportError_(f"{what} must be a 40-character lowercase hex commit SHA")
    return value


_DIFF_GIT = re.compile(r"^diff --git a/(.+) b/(.+)$")
_DIFF_FILE = re.compile(r"^(?:---|\+\+\+) (?:a/|b/)?(.+?)(?:\t.*)?$")
_DIFF_RENAME = re.compile(r"^(?:rename|copy) (?:from|to) (.+)$")


def check_patch_paths(patch: str, what: str) -> None:
    """Every path named in a unified diff must be a safe relative repo path (no execution)."""
    if not patch.startswith("diff --git "):
        raise ImportError_(f"{what} is not a git unified diff")
    for line in patch.split("\n"):
        paths: list[str] = []
        if m := _DIFF_GIT.match(line):
            paths = [m.group(1), m.group(2)]
        elif line.startswith(("--- ", "+++ ")) and (m := _DIFF_FILE.match(line)):
            if m.group(1) != "/dev/null":
                paths = [m.group(1)]
        elif m := _DIFF_RENAME.match(line):
            paths = [m.group(1)]
        for p in paths:
            try:
                validate_path(p)
            except ValueError as exc:
                raise ImportError_(f"{what} names an unsafe path: {p!r}") from exc


def check_created_at(value: Any, what: str) -> str:
    check_text(value, what, max_chars=64)
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ImportError_(f"{what} is not an ISO-8601 timestamp") from exc
    return str(value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ImportError_(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _reject_constant(name: str) -> Any:
    raise ImportError_(f"non-finite JSON number {name} is not allowed")


def parse_json(raw: bytes) -> Any:
    try:
        return json.loads(
            raw.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except RecursionError as exc:
        raise ImportError_("JSON nesting is too deep") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImportError_(f"malformed JSON: {exc}") from exc


def read_bounded(source: Path | bytes, limits: ReadLimits) -> bytes:
    if isinstance(source, bytes):
        raw = source
    else:
        with source.open("rb") as fh:  # one bounded read, robust to files that grow after stat()
            raw = fh.read(limits.max_bytes + 1)
    if len(raw) > limits.max_bytes:
        raise ImportError_(f"input exceeds {limits.max_bytes} bytes")
    return raw


def read_records(
    source: Path | bytes, fmt: str | None, limits: ReadLimits
) -> tuple[bytes, list[Any]]:
    """Return (raw bytes, parsed top-level records) for a JSON array or JSONL file."""
    if fmt is None and isinstance(source, Path):
        fmt = {".json": "json", ".jsonl": "jsonl"}.get(source.suffix.lower())
    if fmt not in ("json", "jsonl", "json_object"):
        raise ImportError_("fmt must be 'json' or 'jsonl' (or a .json/.jsonl path)")
    raw = read_bounded(source, limits)
    if fmt == "json_object":  # whole-document JSON of any top-level type (custom suites)
        return raw, parse_json(raw)
    if fmt == "json":
        data = parse_json(raw)
        if not isinstance(data, list):
            raise ImportError_("JSON input must be an array of records")
        records = data
    else:
        records = []
        for n, line in enumerate(raw.split(b"\n"), 1):
            if not line.strip():
                continue
            if len(line) > limits.max_record_bytes:
                raise ImportError_(f"line {n} exceeds {limits.max_record_bytes} bytes")
            records.append(parse_json(line))
            if len(records) > limits.max_records:
                raise ImportError_(f"more than {limits.max_records} records")
    if len(records) > limits.max_records:
        raise ImportError_(f"more than {limits.max_records} records")
    return raw, records


def seeded_pick(ids: Iterable[str], n: int, seed: int) -> list[str]:
    """Deterministic, platform- and Python-version-independent sample: rank by SHA-256(seed:id)."""
    ranked = sorted(set(ids), key=lambda i: hashlib.sha256(f"{seed}:{i}".encode()).hexdigest())
    return sorted(ranked[:n])


def select(
    candidates: list[str], spec: SelectionSpec, invalid: Mapping[str, str], all_ids: list[str]
) -> tuple[list[str], list[dict[str, str]]]:
    """Apply invalid -> include list -> explicit exclusions -> seeded sample. Returns (included,
    excluded[{task_id, reason, detail}]); every source ID lands in exactly one of the two."""
    known = set(all_ids)
    for tid in (*(spec.include_ids or ()), *spec.exclusions):
        if tid not in known:
            raise ImportError_(f"selection names unknown task id {tid!r}")
    excluded: dict[str, dict[str, str]] = {
        t: {"task_id": t, "reason": "invalid_record", "detail": d} for t, d in invalid.items()
    }
    pool = []
    for tid in candidates:
        if spec.include_ids is not None and tid not in spec.include_ids:
            excluded[tid] = {"task_id": tid, "reason": "not_in_include_list", "detail": ""}
        elif tid in spec.exclusions:
            excluded[tid] = {
                "task_id": tid,
                "reason": "explicit_exclusion",
                "detail": spec.exclusions[tid],
            }
        else:
            pool.append(tid)
    if spec.sample_size is not None and spec.sample_size < len(pool):
        keep = set(seeded_pick(pool, spec.sample_size, spec.seed))
        for tid in pool:
            if tid not in keep:
                detail = f"seed={spec.seed} sample_size={spec.sample_size}"
                excluded[tid] = {
                    "task_id": tid,
                    "reason": "not_selected_by_seeded_sample",
                    "detail": detail,
                }
        pool = [t for t in pool if t in keep]
    if not pool:
        raise ImportError_("selection left no tasks")
    return sorted(pool), [excluded[t] for t in sorted(excluded)]


def build_suite(
    *,
    kind: str,
    suite_id: str,
    suite_version: str,
    source: SourceInfo,
    raw: bytes,
    n_records: int,
    spec: SelectionSpec,
    tasks: list[dict[str, Any]],
    excluded: list[dict[str, str]],
    ignored_fields: list[str],
    extra_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    for what, v in (("suite_id", suite_id), ("suite_version", suite_version)):
        if not SLUG.fullmatch(v):
            raise ImportError_(f"{what} must match {SLUG.pattern}")
    digest = hashlib.sha256(raw).hexdigest()
    if source.expected_sha256 is not None and source.expected_sha256 != digest:
        raise ImportError_("source bytes do not match expected_sha256 (pin violated)")
    tasks = sorted(tasks, key=lambda t: t["task_id"])
    suite: dict[str, Any] = {
        "schema": SUITE_SCHEMA,
        "importer_version": IMPORTER_VERSION,
        "kind": kind,
        "suite_id": suite_id,
        "suite_version": suite_version,
        "provenance": {
            "source": {
                **asdict(source),
                "terms_review": asdict(source.terms_review),
                "sha256": digest,
                "bytes": len(raw),
                "record_count": n_records,
            },
            "selection": {
                "method": "seeded_sample" if spec.sample_size is not None else "all_remaining",
                "seed": spec.seed,
                "sample_size": spec.sample_size,
                "include_ids": list(spec.include_ids) if spec.include_ids is not None else None,
                "included_ids": [t["task_id"] for t in tasks],
                "excluded": excluded,
            },
            "ignored_fields": sorted(set(ignored_fields)),
            **(dict(extra_provenance) if extra_provenance else {}),
        },
        "tasks": tasks,
    }
    return seal(suite)


def seal(suite: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in suite.items() if k not in ("tasks_hash", "suite_hash")}
    suite["tasks_hash"] = fingerprint(body["tasks"])
    suite["suite_hash"] = fingerprint(body)
    return suite
